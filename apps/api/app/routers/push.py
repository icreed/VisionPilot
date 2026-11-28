"""Web Push subscriptions for the PWA.

Behind ``feature.push`` (404 while off). Every query carries ``org_id``. Members see and delete
their own subscriptions, admins see and delete the whole organisation's. The endpoint and keys
are write-only: responses carry only the push service host, so a leaked list response cannot be
used to push to someone's browser.
"""

from __future__ import annotations

import ipaddress
from datetime import datetime
from typing import Annotated
from urllib.parse import urlsplit

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import Field
from visionpilot_core.actions.runtime import get_action_runtime
from visionpilot_core.crypto import encrypt_secret
from visionpilot_core.enums import UserRole
from visionpilot_core.schema import CamelModel
from visionpilot_core.webpush import WebPushError, b64url_decode

from ..config import get_settings
from ..deps import CurrentUserDep, SessionDep, require_flag, require_member
from ..models import PushSubscription
from ..pagination import Page, paginate
from ..schemas import OkResponse
from ..services import audit
from ..services.action_runtime import load_vapid_keys

FLAG = "feature.push"

router = APIRouter(
    prefix="/push",
    tags=["push"],
    dependencies=[Depends(require_member), Depends(require_flag(FLAG))],
)

TEST_LIMIT = (5, 60.0)


class PushKeys(CamelModel):
    p256dh: str = Field(min_length=80, max_length=120)
    auth: str = Field(min_length=20, max_length=40)


class PushSubscribeRequest(CamelModel):
    endpoint: str = Field(min_length=12, max_length=1000)
    keys: PushKeys
    user_agent: str | None = Field(default=None, max_length=300)


class PushSubscriptionOut(CamelModel):
    id: str
    user_id: str
    #: Host of the push service only (for example fcm.googleapis.com).
    service: str
    user_agent: str | None
    created_at: datetime
    last_success_at: datetime | None


class PublicKeyOut(CamelModel):
    public_key: str


def _out(sub: PushSubscription) -> PushSubscriptionOut:
    return PushSubscriptionOut(
        id=sub.id,
        user_id=sub.user_id,
        service=urlsplit(sub.endpoint).hostname or "",
        user_agent=sub.user_agent,
        created_at=sub.created_at,
        last_success_at=sub.last_success_at,
    )


def _check_endpoint(endpoint: str) -> None:
    """Syntax and literal-IP check. The full DNS check runs on every send."""
    bad = HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid push endpoint")
    try:
        parts = urlsplit(endpoint)
        parts.port  # noqa: B018 - raises ValueError on a bad port
    except ValueError:
        raise bad from None
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise bad
    try:
        ipaddress.ip_address(parts.hostname)
    except ValueError:
        pass
    else:
        raise bad
    host = parts.hostname.lower().rstrip(".")
    suffixes = [
        s.strip().lower().strip(".")
        for s in get_settings().PUSH_ENDPOINT_HOST_SUFFIXES.split(",")
        if s.strip()
    ]
    if not any(host == s or host.endswith("." + s) for s in suffixes):
        raise bad


def _check_keys(keys: PushKeys) -> None:
    try:
        if len(b64url_decode(keys.p256dh)) != 65 or len(b64url_decode(keys.auth)) != 16:
            raise WebPushError("bad length")
    except Exception:  # noqa: BLE001
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid subscription keys"
        ) from None


@router.get("/public-key", response_model=PublicKeyOut)
async def public_key() -> PublicKeyOut:
    keys = load_vapid_keys()
    if keys is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Push is not configured"
        )
    return PublicKeyOut(public_key=keys.public_b64)


@router.post(
    "/subscriptions", response_model=PushSubscriptionOut, status_code=status.HTTP_201_CREATED
)
async def subscribe(
    body: PushSubscribeRequest, session: SessionDep, user: CurrentUserDep
) -> PushSubscriptionOut:
    _check_endpoint(body.endpoint)
    _check_keys(body.keys)
    key = get_settings().CREDENTIAL_ENCRYPTION_KEY

    existing = (
        await session.execute(
            sa.select(PushSubscription).where(PushSubscription.endpoint == body.endpoint)
        )
    ).scalar_one_or_none()
    if existing is not None and (existing.org_id != user.org_id or existing.user_id != user.id):
        # Another account holds this browser registration. Do not reveal whose.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Endpoint already registered"
        )

    sub = existing or PushSubscription(org_id=user.org_id, user_id=user.id, endpoint=body.endpoint)
    sub.p256dh = body.keys.p256dh
    sub.auth_encrypted = encrypt_secret(body.keys.auth, key)
    sub.user_agent = body.user_agent
    session.add(sub)
    await session.flush()
    await audit.record(
        session,
        action="push.subscribed",
        target_type="push_subscription",
        target_id=sub.id,
        org_id=user.org_id,
        actor_id=user.id,
    )
    await session.commit()
    return _out(sub)


@router.get("/subscriptions", response_model=Page[PushSubscriptionOut])
async def list_subscriptions(
    session: SessionDep,
    user: CurrentUserDep,
    limit: Annotated[int | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[PushSubscriptionOut]:
    query = sa.select(PushSubscription).where(PushSubscription.org_id == user.org_id)
    own_only = not user.can(UserRole.ADMIN)
    if own_only:
        query = query.where(PushSubscription.user_id == user.id)
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=PushSubscription.created_at,
        id_col=PushSubscription.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={"org": user.org_id, "own": user.id if own_only else None},
    )
    return Page[PushSubscriptionOut](items=[_out(r[0]) for r in rows], next_cursor=next_cursor)


@router.delete("/subscriptions/{subscription_id}", response_model=OkResponse)
async def unsubscribe(
    subscription_id: str, session: SessionDep, user: CurrentUserDep
) -> OkResponse:
    query = sa.select(PushSubscription).where(
        PushSubscription.id == subscription_id, PushSubscription.org_id == user.org_id
    )
    if not user.can(UserRole.ADMIN):
        query = query.where(PushSubscription.user_id == user.id)
    sub = (await session.execute(query)).scalar_one_or_none()
    if sub is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    await audit.record(
        session,
        action="push.unsubscribed",
        target_type="push_subscription",
        target_id=sub.id,
        org_id=user.org_id,
        actor_id=user.id,
    )
    await session.delete(sub)
    await session.commit()
    return OkResponse()


@router.post("/test", response_model=OkResponse)
async def send_test(request: Request, user: CurrentUserDep) -> OkResponse:
    """Push a test notification to the caller's own subscriptions."""
    decision = await request.app.state.rate_limiter.check(
        f"push-test:{user.id}", TEST_LIMIT[0], TEST_LIMIT[1], fail_closed=False
    )
    if not decision.allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many requests",
            headers={"Retry-After": str(decision.retry_after)},
        )
    runtime = get_action_runtime()
    if runtime is None or load_vapid_keys() is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Push is not configured"
        )
    outcome = await runtime.push_send(
        user.org_id,
        user.id,
        {"title": "VisionPilot", "body": "Test notification", "url": "/events", "tag": "test"},
    )
    if outcome.sent == 0:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="No subscription accepted the notification",
        )
    return OkResponse()
