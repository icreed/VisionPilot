"""Browser camera publishing, ONVIF discovery and the MediaMTX auth hook.

Every route here except the hook needs a signed-in user and answers 404 while its flag is off.
The hook is called by MediaMTX, not by a user, and is protected by a shared secret.
"""

from __future__ import annotations

import base64
import logging
from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, model_validator
from visionpilot_core.crypto import decrypt_secret
from visionpilot_core.devices.adapters import UnsafeTarget
from visionpilot_core.enums import SourceKind
from visionpilot_core.schema import CamelModel

from ..config import get_settings
from ..deps import AdminDep, ClientIpDep, SessionDep, require_flag, require_member
from ..models import CameraSource
from ..pagination import Page, clamp_limit
from ..schemas import DiscoveredCameraOut, OkResponse, PublishTokenOut
from ..services import audit, connection_test, onvif, onvif_media
from ..services import camera_sources as cams
from ..services.netguard import UnsafeUrl
from ..services.safefetch import safe_request

log = logging.getLogger(__name__)

router = APIRouter(
    prefix="/sources",
    tags=["sources"],
    dependencies=[Depends(require_member)],
)

#: Unauthenticated by user, authenticated by shared secret.
media_router = APIRouter(prefix="/media", tags=["media"])

TOKEN_LIMIT = (10, 60.0)
PROFILE_LIMIT = (6, 60.0)
TEST_LIMIT = (10, 60.0)
DISCOVER_LIMIT = (6, 60.0)
HOOK_FAILURE_LIMIT = (30, 60.0)
#: Wrong ?secret= values per source address. MediaMTX always sends the right one.
HOOK_SECRET_LIMIT = (10, 60.0)


def _not_found(detail: str = "Not found") -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=detail)


async def _limit(request: Request, key: str, rule: tuple[int, float]) -> None:
    decision = await request.app.state.rate_limiter.check(key, rule[0], rule[1], fail_closed=False)
    if not decision.allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many requests",
            headers={"Retry-After": str(decision.retry_after)},
        )


async def _owned_browser_source(session: SessionDep, org_id: str, source_id: str) -> CameraSource:
    """Org filter is part of the query; another org's id looks like a missing one."""
    source = (
        await session.execute(
            sa.select(CameraSource).where(
                CameraSource.id == source_id,
                CameraSource.org_id == org_id,
                CameraSource.kind == SourceKind.BROWSER_CAMERA,
            )
        )
    ).scalar_one_or_none()
    if source is None:
        raise _not_found("Camera source not found")
    return source


# ---------------------------------------------------------------- publish token


@router.post(
    "/{source_id}/publish-token",
    response_model=PublishTokenOut,
    dependencies=[Depends(require_flag(cams.BROWSER_FLAG))],
)
async def create_publish_token(
    source_id: str,
    request: Request,
    session: SessionDep,
    user: AdminDep,
    ip: ClientIpDep,
) -> PublishTokenOut:
    """Mint a short-lived, single-use token. A new one replaces any earlier token."""
    await _limit(request, f"publish-token:{user.id}", TOKEN_LIMIT)
    source = await _owned_browser_source(session, user.org_id, source_id)
    if not cams.browser_camera_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Browser cameras are not configured on this server",
        )
    token, expires = await cams.mint_publish_token(session, source)
    await audit.record(
        session,
        action="source.publish_token_issued",
        target_type="camera_source",
        target_id=source.id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
    )
    await session.commit()
    return PublishTokenOut(token=token, expires_at=expires, whip_url=cams.whip_url(source.id))


@router.post(
    "/{source_id}/stop-publish",
    response_model=OkResponse,
    dependencies=[Depends(require_flag(cams.BROWSER_FLAG))],
)
async def stop_publish(
    source_id: str,
    session: SessionDep,
    user: AdminDep,
    ip: ClientIpDep,
) -> OkResponse:
    """Revoke the token and ask MediaMTX to drop a live session."""
    source = await _owned_browser_source(session, user.org_id, source_id)
    await cams.revoke_publish_token(session, source)
    await audit.record(
        session,
        action="source.publish_stopped",
        target_type="camera_source",
        target_id=source.id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
    )
    await session.commit()
    await cams.kick_publisher(source.id)
    return OkResponse()


# ---------------------------------------------------------------- ONVIF


@router.get(
    "/onvif/discover",
    response_model=Page[DiscoveredCameraOut],
    dependencies=[Depends(require_flag(cams.ONVIF_FLAG))],
)
async def discover_onvif(
    request: Request,
    user: AdminDep,
    limit: Annotated[int | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
    refresh: Annotated[bool, Query()] = False,
) -> Page[DiscoveredCameraOut]:
    """WS-Discovery probe from the API host's network, keyset paged by address.

    Only the first page (or ``refresh=true``) sends a probe; later pages reuse that result for
    a minute. Cameras on other networks need the on-site connector.
    """
    if cursor is None or refresh:
        await _limit(request, f"onvif:{user.org_id}", DISCOVER_LIMIT)
    found = await onvif.discover_cached(user.org_id, refresh=refresh and cursor is None)
    try:
        chunk, next_cursor = onvif.page(found, after=cursor, limit=clamp_limit(limit))
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid cursor"
        ) from None
    return Page[DiscoveredCameraOut](
        items=[
            DiscoveredCameraOut(
                address=c.address,
                xaddrs=list(c.xaddrs),
                urn=c.urn,
                name=c.name,
                hardware=c.hardware,
                location=c.location,
            )
            for c in chunk
        ],
        next_cursor=next_cursor,
    )


# ---------------------------------------------------------------- ONVIF profiles


class OnvifProfilesRequest(CamelModel):
    xaddr: Annotated[str, Field(min_length=8, max_length=500)]
    username: Annotated[str | None, Field(max_length=120)] = None
    password: Annotated[str | None, Field(max_length=200)] = None


class OnvifProfileOut(CamelModel):
    token: str
    name: str
    codec: str | None
    width: int | None
    height: int | None
    fps: float | None
    stream_uri: str | None


@router.post(
    "/onvif/profiles",
    response_model=Page[OnvifProfileOut],
    dependencies=[Depends(require_flag(cams.ONVIF_PROFILES_FLAG))],
)
async def onvif_profiles(
    body: OnvifProfilesRequest,
    request: Request,
    user: AdminDep,
    ip: ClientIpDep,
    session: SessionDep,
) -> Page[OnvifProfileOut]:
    """Media profiles and stream URIs of the camera at ``xaddr``.

    The request goes through the SSRF guard, so only public camera addresses work from the API.
    A camera on a private network needs the on-site connector. The password is used for this one
    call and is not stored, logged or returned. Stream URIs come back without credentials.
    """
    await _limit(request, f"onvif-profiles:{user.id}", PROFILE_LIMIT)

    async def sender(req):  # noqa: ANN001, ANN202
        return await safe_request(req, schemes=frozenset({"http", "https"}))

    try:
        profiles = await onvif_media.fetch_profiles(
            body.xaddr, body.username, body.password, sender
        )
    except UnsafeTarget as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"That address cannot be reached from the server: {exc}. "
            "Cameras on a private network need the on-site connector.",
        ) from None
    except onvif_media.OnvifError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from None
    except Exception as exc:  # noqa: BLE001 - network, TLS, timeout
        log.info("onvif profile fetch failed: %s", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail="The camera did not answer"
        ) from None
    await audit.record(
        session,
        action="source.onvif_profiles_read",
        target_type="camera_source",
        org_id=user.org_id,
        actor_id=user.id,
        metadata={"profiles": len(profiles)},
        ip=ip,
    )
    await session.commit()
    return Page[OnvifProfileOut](
        items=[
            OnvifProfileOut(
                token=p.token,
                name=p.name,
                codec=p.codec,
                width=p.width,
                height=p.height,
                fps=p.fps,
                stream_uri=p.stream_uri,
            )
            for p in profiles
        ],
        next_cursor=None,
    )


# ---------------------------------------------------------------- connection test


class ConnectionTestRequest(CamelModel):
    """Test a saved source (``source_id``) or an address not yet saved (``stream_url``)."""

    source_id: Annotated[str | None, Field(max_length=32)] = None
    stream_url: Annotated[str | None, Field(max_length=1000)] = None
    kind: SourceKind = SourceKind.RTSP_DIRECT
    #: Used when the URL carries no credentials of its own.
    username: Annotated[str | None, Field(max_length=120)] = None
    password: Annotated[str | None, Field(max_length=200)] = None

    @model_validator(mode="after")
    def _one_target(self) -> ConnectionTestRequest:
        if (self.source_id is None) == (self.stream_url is None):
            raise ValueError("send either sourceId or streamUrl")
        return self


class ConnectionTestOut(CamelModel):
    ok: bool
    codec: str | None = None
    width: int | None = None
    height: int | None = None
    latency_ms: int | None = None
    snapshot_base64: str | None = None
    error: str | None = None


@router.post(
    "/test-connection",
    response_model=ConnectionTestOut,
    dependencies=[Depends(require_flag(connection_test.FLAG))],
)
async def test_connection(
    body: ConnectionTestRequest,
    request: Request,
    session: SessionDep,
    user: AdminDep,
    ip: ClientIpDep,
) -> ConnectionTestOut:
    """Grab one frame and report codec, resolution, latency and a snapshot.

    Credentials are never returned or logged. A saved source's URL is decrypted in memory only.
    """
    await _limit(request, f"conn-test:{user.id}", TEST_LIMIT)
    settings = get_settings()
    source: CameraSource | None = None
    kind = body.kind
    if body.source_id is not None:
        source = (
            await session.execute(
                sa.select(CameraSource).where(
                    CameraSource.id == body.source_id, CameraSource.org_id == user.org_id
                )
            )
        ).scalar_one_or_none()
        if source is None:
            raise _not_found("Camera source not found")
        if source.kind not in (SourceKind.RTSP_DIRECT, SourceKind.HTTP_MJPEG, SourceKind.HLS):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="This kind of source cannot be tested from the server",
            )
        kind = source.kind
        needed = cams.KIND_FLAGS.get(kind)
        if needed and not await cams.flag_on(
            request.app.state.flags, session, user.org_id, user.id, needed
        ):
            raise _not_found()
        url = decrypt_secret(source.encrypted_url, settings.CREDENTIAL_ENCRYPTION_KEY)
    else:
        assert body.stream_url is not None  # enforced by the model validator
        if kind not in (SourceKind.RTSP_DIRECT, SourceKind.HTTP_MJPEG, SourceKind.HLS):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="This kind of source cannot be tested from the server",
            )
        needed = cams.KIND_FLAGS.get(kind)
        if needed and not await cams.flag_on(
            request.app.state.flags, session, user.org_id, user.id, needed
        ):
            raise _not_found()
        try:
            url = cams.check_url_syntax(kind, body.stream_url)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
            ) from None
        if body.username and "@" not in url.split("/", 3)[2]:
            url = connection_test.with_credentials(url, body.username, body.password)

    try:
        report = await connection_test.run_test(request.app.state.frame_grabber, kind, url)
    except (UnsafeUrl, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"That address is not allowed: {exc}",
        ) from None

    if report.ok and source is not None:
        source.codec = source.codec or report.codec
        source.width = source.width or report.width
        source.height = source.height or report.height
    await audit.record(
        session,
        action="source.connection_tested",
        target_type="camera_source",
        target_id=source.id if source else None,
        org_id=user.org_id,
        actor_id=user.id,
        # Never the URL: it may carry a password.
        metadata={"ok": report.ok, "kind": kind.value, "latencyMs": report.latency_ms},
        ip=ip,
    )
    await session.commit()
    return ConnectionTestOut(
        ok=report.ok,
        codec=report.codec,
        width=report.width,
        height=report.height,
        latency_ms=report.latency_ms,
        snapshot_base64=report.snapshot_base64,
        error=report.error,
    )


# ---------------------------------------------------------------- MediaMTX auth hook


class MediaAuthRequest(BaseModel):
    """The JSON MediaMTX posts to ``externalAuthenticationURL``. Unknown fields are ignored."""

    model_config = ConfigDict(extra="ignore")

    user: str = ""
    password: str = ""
    token: str = ""
    ip: str = ""
    action: str = ""
    path: str = ""
    protocol: str = ""


def hook_secret_from_request(request: Request, query_secret: str, *, allow_query: bool) -> str:
    """The hook secret, preferring places that proxies and access logs do not record.

    ``X-Hook-Secret`` header first, then the password of HTTP Basic auth (what an HTTP client
    sends for ``http://user:secret@host/...``), then the query string only when explicitly
    allowed.
    """
    header = request.headers.get("x-hook-secret")
    if header:
        return header[:200]
    authorization = request.headers.get("authorization", "")
    scheme, _, value = authorization.partition(" ")
    if scheme.lower() == "basic" and value:
        try:
            decoded = base64.b64decode(value.strip(), validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            decoded = ""
        _, sep, password = decoded.partition(":")
        if sep:
            return password[:200]
    return query_secret if allow_query else ""


@media_router.post("/auth", include_in_schema=False)
async def media_auth(
    body: MediaAuthRequest,
    request: Request,
    session: SessionDep,
    ip: ClientIpDep,
    secret: Annotated[str, Query(max_length=200)] = "",
) -> Response:
    """200 allows the request, 401 refuses it. The reason is never given to the caller."""
    settings = get_settings()
    presented = hook_secret_from_request(
        request, secret, allow_query=settings.MEDIAMTX_HOOK_ALLOW_QUERY_SECRET
    )
    if not cams.secrets_equal(presented, settings.MEDIAMTX_HOOK_SECRET):
        # Not MediaMTX. Throttle guessing per source address, and do not reveal the route.
        decision = await request.app.state.rate_limiter.check(
            f"mediaauth-secret:{ip or 'unknown'}", *HOOK_SECRET_LIMIT, fail_closed=False
        )
        if not decision.allowed:
            return Response(status_code=status.HTTP_429_TOO_MANY_REQUESTS)
        raise _not_found()

    allowed = await _decide(session, request, body, settings)
    if allowed:
        await session.commit()
        return Response(status_code=status.HTTP_200_OK)
    await session.rollback()
    decision = await request.app.state.rate_limiter.check(
        f"mediaauth:{body.ip or 'unknown'}", *HOOK_FAILURE_LIMIT, fail_closed=False
    )
    code = status.HTTP_401_UNAUTHORIZED if decision.allowed else status.HTTP_429_TOO_MANY_REQUESTS
    return Response(status_code=code)


async def _decide(session, request: Request, body: MediaAuthRequest, settings) -> bool:  # noqa: ANN001
    if body.action == "api":
        return cams.secrets_equal(body.user, settings.MEDIAMTX_API_USER) and cams.secrets_equal(
            body.password, settings.MEDIAMTX_API_PASSWORD
        )
    if not cams.path_is_source_id(body.path):
        return False

    if body.action == "read":
        # Only the ingest workers read, over internal RTSP. Public playback is not offered.
        if not (
            body.protocol == "rtsp"
            and cams.secrets_equal(body.user, settings.MEDIAMTX_READ_USER)
            and cams.secrets_equal(body.password, settings.MEDIAMTX_READ_PASSWORD)
        ):
            return False
        found = (
            await session.execute(
                sa.select(CameraSource.id).where(
                    CameraSource.id == body.path, CameraSource.kind == SourceKind.BROWSER_CAMERA
                )
            )
        ).scalar_one_or_none()
        return found is not None

    if body.action == "publish":
        if body.protocol != "webrtc":
            return False
        presented = body.token or body.password
        if not presented:
            return False
        org_id = (
            await session.execute(
                sa.select(CameraSource.org_id).where(CameraSource.id == body.path)
            )
        ).scalar_one_or_none()
        if org_id is None:
            return False
        # A flag switched off after the token was minted must stop publishing too.
        if not await cams.flag_on(
            request.app.state.flags, session, org_id, None, cams.BROWSER_FLAG
        ):
            return False
        return await cams.consume_publish_token(session, body.path, presented, body.ip, settings)

    return False
