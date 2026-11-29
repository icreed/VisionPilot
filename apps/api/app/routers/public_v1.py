"""Versioned public API, mounted as its own ASGI app at ``/api/public`` (P5-18, P5-20).

Own app so it has its own OpenAPI document and docs page (``/api/public/docs``) that lists only
what customers may call. Authentication is a bearer API key. Every query is scoped to the key's
organisation. The shared flag service and rate limiter are attached by ``create_app``.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Annotated

import sqlalchemy as sa
from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from visionpilot_core.enums import EventStatus
from visionpilot_core.schema import CamelModel

from ..deps import ClientIpDep, SessionDep
from ..models import CameraSource, Event, Organization
from ..pagination import Page, paginate
from ..services import publicapi
from ..services.flags import EvalContext
from ..services.planlimits import PUBLIC_API_RPM, plan_setting

log = logging.getLogger(__name__)

API_FLAG = "feature.public_api"
LIMIT_FLAG = "feature.public_api_rate_limits"
WINDOW_SECONDS = 60.0

_bearer = HTTPBearer(auto_error=False, description="API key from Settings, Developers")

TAGS = [
    {"name": "events", "description": "Detections raised by your triggers."},
    {"name": "cameras", "description": "Your camera sources."},
    {"name": "account", "description": "Information about the calling key."},
]


#: Failed key lookups per client IP: 30 a minute, 100 an hour.
AUTH_FAIL_TIERS = [(30, 60.0), (100, 3600.0)]


def _unauthorised() -> HTTPException:
    return HTTPException(
        status.HTTP_401_UNAUTHORIZED,
        "Invalid or missing API key",
        headers={"WWW-Authenticate": "Bearer"},
    )


async def authenticate(
    request: Request,
    session: SessionDep,
    ip: ClientIpDep,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)] = None,
) -> publicapi.KeyIdentity:
    """Key check, flag check, then rate limits. 401 never says which part failed."""
    if credentials is None or not credentials.credentials:
        raise _unauthorised()
    limiter = request.app.state.rate_limiter
    fail_key = f"pub-auth-fail:{ip}"
    wait = await limiter.blocked_for(fail_key, AUTH_FAIL_TIERS, fail_closed=False)
    if wait:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Too many failed attempts",
            headers={"Retry-After": str(wait)},
        )
    identity = await publicapi.authenticate(session, credentials.credentials)
    if identity is None:
        await limiter.record(fail_key, AUTH_FAIL_TIERS[-1][1])
        raise _unauthorised()

    plan = (
        await session.execute(
            sa.select(Organization.plan).where(Organization.id == identity.org_id)
        )
    ).scalar_one_or_none()
    ctx = EvalContext(org_id=identity.org_id, plan=plan)
    flags = request.app.state.flags
    if not await flags.is_enabled(session, API_FLAG, ctx):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "The public API is not enabled")

    if await flags.is_enabled(session, LIMIT_FLAG, ctx):
        plan_rpm = await plan_setting(session, identity.org_id, PUBLIC_API_RPM)
        key_rpm = min(identity.rate_limit_per_minute or plan_rpm, plan_rpm)
        for bucket, limit in (
            (f"pub-key:{identity.key_id}", key_rpm),
            (f"pub-org:{identity.org_id}", plan_rpm),
        ):
            decision = await limiter.check(bucket, limit, WINDOW_SECONDS)
            if not decision.allowed:
                raise HTTPException(
                    status.HTTP_429_TOO_MANY_REQUESTS,
                    "Rate limit exceeded",
                    headers={"Retry-After": str(decision.retry_after)},
                )
    return identity


Identity = Annotated[publicapi.KeyIdentity, Depends(authenticate)]


def require_scope(scope: str):
    async def _guard(identity: Identity) -> publicapi.KeyIdentity:
        if scope not in identity.scopes:
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"Key lacks the {scope} scope")
        return identity

    return _guard


class EventOut(CamelModel):
    id: str
    camera_id: str
    trigger_id: str
    status: str
    summary: str
    confidence: float
    captured_at: datetime
    detected_at: datetime


class CameraOut(CamelModel):
    id: str
    name: str
    location: str | None
    status: str
    last_frame_at: datetime | None


class WhoAmI(CamelModel):
    key_id: str
    organization_id: str
    scopes: list[str]


def _event_out(e: Event) -> EventOut:
    return EventOut(
        id=e.id,
        camera_id=e.source_id,
        trigger_id=e.trigger_id,
        status=e.status.value,
        summary=e.summary,
        confidence=e.confidence,
        captured_at=e.captured_at,
        detected_at=e.detected_at,
    )


def build_public_app() -> FastAPI:
    app = FastAPI(
        title="VisionPilot Public API",
        version="1.0.0",
        description=(
            "Read access to your events and cameras. Send `Authorization: Bearer <key>`. "
            "Lists return `{items, nextCursor}`; pass `nextCursor` back as `cursor`. "
            "Exceeding the plan rate limit returns 429 with a `Retry-After` header."
        ),
        openapi_tags=TAGS,
        docs_url="/docs",
        openapi_url="/openapi.json",
        redoc_url=None,
    )

    @app.exception_handler(Exception)
    async def unhandled(_request: Request, exc: Exception) -> JSONResponse:
        log.exception("public api error: %s", exc)
        return JSONResponse(status_code=500, content={"message": "Internal server error"})

    @app.get("/v1/me", tags=["account"], response_model=WhoAmI)
    async def me(identity: Identity) -> WhoAmI:
        return WhoAmI(
            key_id=identity.key_id,
            organization_id=identity.org_id,
            scopes=sorted(identity.scopes),
        )

    @app.get("/v1/events", tags=["events"], response_model=Page[EventOut])
    async def list_events(
        identity: Annotated[publicapi.KeyIdentity, Depends(require_scope("events:read"))],
        session: SessionDep,
        camera_id: Annotated[str | None, Query(alias="cameraId")] = None,
        status_filter: Annotated[EventStatus | None, Query(alias="status")] = None,
        since: Annotated[
            datetime | None, Query(description="Only events detected after this")
        ] = None,
        limit: Annotated[int | None, Query(ge=1, le=200)] = None,
        cursor: Annotated[str | None, Query()] = None,
    ) -> Page[EventOut]:
        query = sa.select(Event).where(Event.org_id == identity.org_id)
        if camera_id:
            query = query.where(Event.source_id == camera_id)
        if status_filter:
            query = query.where(Event.status == status_filter)
        if since:
            query = query.where(Event.detected_at > since)
        rows, next_cursor = await paginate(
            session,
            query,
            sort_col=Event.detected_at,
            id_col=Event.id,
            limit=limit,
            cursor=cursor,
            key_of=lambda r: (r[0].detected_at, r[0].id),
            filters={
                "camera": camera_id,
                "status": status_filter.value if status_filter else None,
                "since": since.isoformat() if since else None,
            },
        )
        return Page[EventOut](items=[_event_out(r[0]) for r in rows], next_cursor=next_cursor)

    @app.get("/v1/events/{event_id}", tags=["events"], response_model=EventOut)
    async def get_event(
        event_id: str,
        identity: Annotated[publicapi.KeyIdentity, Depends(require_scope("events:read"))],
        session: SessionDep,
    ) -> EventOut:
        event = (
            await session.execute(
                sa.select(Event).where(Event.id == event_id, Event.org_id == identity.org_id)
            )
        ).scalar_one_or_none()
        if event is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
        return _event_out(event)

    @app.get("/v1/cameras", tags=["cameras"], response_model=Page[CameraOut])
    async def list_cameras(
        identity: Annotated[publicapi.KeyIdentity, Depends(require_scope("cameras:read"))],
        session: SessionDep,
        limit: Annotated[int | None, Query(ge=1, le=200)] = None,
        cursor: Annotated[str | None, Query()] = None,
    ) -> Page[CameraOut]:
        rows, next_cursor = await paginate(
            session,
            sa.select(CameraSource).where(CameraSource.org_id == identity.org_id),
            sort_col=CameraSource.created_at,
            id_col=CameraSource.id,
            limit=limit,
            cursor=cursor,
            key_of=lambda r: (r[0].created_at, r[0].id),
        )
        return Page[CameraOut](
            items=[
                CameraOut(
                    id=c.id,
                    name=c.name,
                    location=c.location,
                    status=c.status.value,
                    last_frame_at=c.last_frame_at,
                )
                for (c,) in rows
            ],
            next_cursor=next_cursor,
        )

    return app
