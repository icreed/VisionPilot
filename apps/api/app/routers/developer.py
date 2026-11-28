"""Dashboard management of public API keys and outbound webhook endpoints (P5-18, P5-19).

Admin role. Each half sits behind its own flag. Secrets (the API key and the webhook signing
secret) are returned once, on creation or rotation, and never again.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Annotated, Any

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import Field, field_validator
from visionpilot_core.schema import CamelModel

from ..deps import AdminDep, ClientIpDep, SessionDep, require_admin, require_flag
from ..models import PublicApiKey, WebhookDelivery, WebhookEndpoint
from ..pagination import Page, paginate
from ..services import audit, publicapi, webhooks
from ..services.netguard import UnsafeUrl

log = logging.getLogger(__name__)

KEYS_FLAG = "feature.public_api"
HOOKS_FLAG = "feature.outbound_webhooks"
MAX_KEYS = 25
MAX_ENDPOINTS = 10

keys_router = APIRouter(
    prefix="/api-keys",
    tags=["public-api"],
    dependencies=[Depends(require_admin), Depends(require_flag(KEYS_FLAG))],
)
hooks_router = APIRouter(
    prefix="/webhook-endpoints",
    tags=["webhooks"],
    dependencies=[Depends(require_admin), Depends(require_flag(HOOKS_FLAG))],
)

LimitQ = Annotated[int | None, Query(ge=1, le=200)]
CursorQ = Annotated[str | None, Query()]


# ============================================================ API keys


class KeyOut(CamelModel):
    id: str
    name: str
    key_prefix: str
    scopes: list[str]
    rate_limit_per_minute: int | None
    last_used_at: datetime | None
    revoked_at: datetime | None
    created_at: datetime


class KeyCreated(KeyOut):
    #: The full key. Shown once.
    key: str


class KeyCreate(CamelModel):
    name: Annotated[str, Field(min_length=1, max_length=120)]
    scopes: Annotated[list[str], Field(min_length=1, max_length=len(publicapi.SCOPES))]
    rate_limit_per_minute: Annotated[int | None, Field(ge=1, le=100_000)] = None

    @field_validator("scopes")
    @classmethod
    def _scopes(cls, value: list[str]) -> list[str]:
        unknown = sorted(set(value) - set(publicapi.SCOPES))
        if unknown:
            raise ValueError(f"unknown scope(s): {', '.join(unknown)}")
        return sorted(set(value))


def _key_out(row: PublicApiKey) -> dict[str, Any]:
    return {
        "id": row.id,
        "name": row.name,
        "key_prefix": row.key_prefix,
        "scopes": [str(s) for s in (row.scopes or [])],
        "rate_limit_per_minute": row.rate_limit_per_minute,
        "last_used_at": row.last_used_at,
        "revoked_at": row.revoked_at,
        "created_at": row.created_at,
    }


@keys_router.get("/scopes", response_model=list[str])
async def list_scopes() -> list[str]:
    return list(publicapi.SCOPES)


@keys_router.get("", response_model=Page[KeyOut])
async def list_keys(
    session: SessionDep, user: AdminDep, limit: LimitQ = None, cursor: CursorQ = None
) -> Page[KeyOut]:
    rows, next_cursor = await paginate(
        session,
        sa.select(PublicApiKey).where(PublicApiKey.org_id == user.org_id),
        sort_col=PublicApiKey.created_at,
        id_col=PublicApiKey.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
    )
    return Page[KeyOut](items=[KeyOut(**_key_out(r[0])) for r in rows], next_cursor=next_cursor)


@keys_router.post("", response_model=KeyCreated, status_code=status.HTTP_201_CREATED)
async def create_key(
    body: KeyCreate, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> KeyCreated:
    active = (
        await session.execute(
            sa.select(sa.func.count())
            .select_from(PublicApiKey)
            .where(PublicApiKey.org_id == user.org_id, PublicApiKey.revoked_at.is_(None))
        )
    ).scalar_one()
    if active >= MAX_KEYS:
        raise HTTPException(status.HTTP_409_CONFLICT, f"At most {MAX_KEYS} active keys")
    full, prefix, digest = publicapi.generate_key()
    row = PublicApiKey(
        org_id=user.org_id,
        name=body.name,
        key_prefix=prefix,
        key_hash=digest,
        scopes=body.scopes,
        rate_limit_per_minute=body.rate_limit_per_minute,
        created_by_id=user.id,
    )
    session.add(row)
    await session.flush()
    await audit.record(
        session,
        action="public_api_key.created",
        target_type="public_api_key",
        target_id=row.id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
        metadata={"scopes": body.scopes, "prefix": prefix},
    )
    await session.commit()
    return KeyCreated(**_key_out(row), key=full)


@keys_router.delete("/{key_id}", response_model=KeyOut)
async def revoke_key(key_id: str, session: SessionDep, user: AdminDep, ip: ClientIpDep) -> KeyOut:
    row = (
        await session.execute(
            sa.select(PublicApiKey).where(
                PublicApiKey.id == key_id, PublicApiKey.org_id == user.org_id
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    if row.revoked_at is None:
        row.revoked_at = datetime.now(UTC)
        await audit.record(
            session,
            action="public_api_key.revoked",
            target_type="public_api_key",
            target_id=row.id,
            org_id=user.org_id,
            actor_id=user.id,
            ip=ip,
        )
    await session.commit()
    return KeyOut(**_key_out(row))


# ============================================================ webhook endpoints


class EndpointOut(CamelModel):
    id: str
    url: str
    description: str | None
    event_types: list[str]
    active: bool
    consecutive_failures: int
    disabled_reason: str | None
    rotating_until: datetime | None
    created_at: datetime


class EndpointCreated(EndpointOut):
    #: Signing secret. Shown once.
    secret: str


def _check_types(value: list[str]) -> list[str]:
    allowed = {"*", *webhooks.EVENT_TYPES}
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise ValueError(f"unknown event type(s): {', '.join(unknown)}")
    return sorted(set(value))


class EndpointCreate(CamelModel):
    url: Annotated[str, Field(min_length=8, max_length=500)]
    description: Annotated[str | None, Field(max_length=200)] = None
    event_types: Annotated[list[str], Field(min_length=1, max_length=10)] = ["*"]  # noqa: RUF012

    @field_validator("event_types")
    @classmethod
    def _types(cls, value: list[str]) -> list[str]:
        return _check_types(value)


class EndpointUpdate(CamelModel):
    url: Annotated[str | None, Field(min_length=8, max_length=500)] = None
    description: Annotated[str | None, Field(max_length=200)] = None
    event_types: Annotated[list[str] | None, Field(min_length=1, max_length=10)] = None
    active: bool | None = None

    @field_validator("event_types")
    @classmethod
    def _types(cls, value: list[str] | None) -> list[str] | None:
        return None if value is None else _check_types(value)


class DeliveryOut(CamelModel):
    id: str
    endpoint_id: str
    event_type: str
    status: str
    attempts: int
    next_attempt_at: datetime | None
    last_status_code: int | None
    last_error: str | None
    delivered_at: datetime | None
    created_at: datetime


def _endpoint_out(row: WebhookEndpoint) -> dict[str, Any]:
    expires = row.previous_secret_expires_at
    if expires is not None and expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    return {
        "id": row.id,
        "url": row.url,
        "description": row.description,
        "event_types": [str(t) for t in (row.event_types or [])],
        "active": row.active,
        "consecutive_failures": row.consecutive_failures,
        "disabled_reason": row.disabled_reason,
        "rotating_until": expires if expires and expires > datetime.now(UTC) else None,
        "created_at": row.created_at,
    }


async def _validated_url(url: str) -> str:
    try:
        await webhooks.validate_url(url)
    except UnsafeUrl as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, f"URL is not allowed: {exc}"
        ) from None
    return url


async def _endpoint(session: SessionDep, org_id: str, endpoint_id: str) -> WebhookEndpoint:
    row = (
        await session.execute(
            sa.select(WebhookEndpoint).where(
                WebhookEndpoint.id == endpoint_id, WebhookEndpoint.org_id == org_id
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    return row


@hooks_router.get("", response_model=Page[EndpointOut])
async def list_endpoints(
    session: SessionDep, user: AdminDep, limit: LimitQ = None, cursor: CursorQ = None
) -> Page[EndpointOut]:
    rows, next_cursor = await paginate(
        session,
        sa.select(WebhookEndpoint).where(WebhookEndpoint.org_id == user.org_id),
        sort_col=WebhookEndpoint.created_at,
        id_col=WebhookEndpoint.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
    )
    return Page[EndpointOut](
        items=[EndpointOut(**_endpoint_out(r[0])) for r in rows], next_cursor=next_cursor
    )


@hooks_router.post("", response_model=EndpointCreated, status_code=status.HTTP_201_CREATED)
async def create_endpoint(
    body: EndpointCreate, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> EndpointCreated:
    count = (
        await session.execute(
            sa.select(sa.func.count())
            .select_from(WebhookEndpoint)
            .where(WebhookEndpoint.org_id == user.org_id)
        )
    ).scalar_one()
    if count >= MAX_ENDPOINTS:
        raise HTTPException(status.HTTP_409_CONFLICT, f"At most {MAX_ENDPOINTS} endpoints")
    await _validated_url(body.url)
    secret = webhooks.new_secret()
    row = WebhookEndpoint(
        org_id=user.org_id,
        url=body.url,
        description=body.description,
        event_types=body.event_types,
        secret_encrypted=webhooks.seal(secret),
    )
    session.add(row)
    await session.flush()
    await audit.record(
        session,
        action="webhook_endpoint.created",
        target_type="webhook_endpoint",
        target_id=row.id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
        metadata={"events": body.event_types},
    )
    await session.commit()
    return EndpointCreated(**_endpoint_out(row), secret=secret)


@hooks_router.patch("/{endpoint_id}", response_model=EndpointOut)
async def update_endpoint(
    endpoint_id: str,
    body: EndpointUpdate,
    session: SessionDep,
    user: AdminDep,
    ip: ClientIpDep,
) -> EndpointOut:
    row = await _endpoint(session, user.org_id, endpoint_id)
    if body.url is not None and body.url != row.url:
        row.url = await _validated_url(body.url)
    if body.description is not None:
        row.description = body.description
    if body.event_types is not None:
        row.event_types = body.event_types
    if body.active is not None:
        row.active = body.active
        if body.active:
            # Re-enabling clears the failure streak that switched it off.
            row.consecutive_failures = 0
            row.disabled_reason = None
    await audit.record(
        session,
        action="webhook_endpoint.updated",
        target_type="webhook_endpoint",
        target_id=row.id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
    )
    await session.commit()
    return EndpointOut(**_endpoint_out(row))


@hooks_router.delete("/{endpoint_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_endpoint(
    endpoint_id: str, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> None:
    row = await _endpoint(session, user.org_id, endpoint_id)
    await session.execute(sa.delete(WebhookDelivery).where(WebhookDelivery.endpoint_id == row.id))
    await session.delete(row)
    await audit.record(
        session,
        action="webhook_endpoint.deleted",
        target_type="webhook_endpoint",
        target_id=endpoint_id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
    )
    await session.commit()


class RotatedOut(CamelModel):
    secret: str
    previous_valid_until: datetime


@hooks_router.post("/{endpoint_id}/rotate-secret", response_model=RotatedOut)
async def rotate_secret(
    endpoint_id: str, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> RotatedOut:
    """New secret now. The old one keeps signing alongside it for 24 hours."""
    row = await _endpoint(session, user.org_id, endpoint_id)
    secret = webhooks.new_secret()
    until = datetime.now(UTC) + webhooks.ROTATION_OVERLAP
    row.previous_secret_encrypted = row.secret_encrypted
    row.previous_secret_expires_at = until
    row.secret_encrypted = webhooks.seal(secret)
    await audit.record(
        session,
        action="webhook_endpoint.secret_rotated",
        target_type="webhook_endpoint",
        target_id=row.id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
    )
    await session.commit()
    return RotatedOut(secret=secret, previous_valid_until=until)


class QueuedOut(CamelModel):
    delivery_id: str


@hooks_router.post("/{endpoint_id}/test", response_model=QueuedOut)
async def send_test(endpoint_id: str, session: SessionDep, user: AdminDep) -> QueuedOut:
    row = await _endpoint(session, user.org_id, endpoint_id)
    delivery = await webhooks.enqueue_one(
        session, row, "webhook.test", {"message": "VisionPilot test delivery"}
    )
    await session.commit()
    return QueuedOut(delivery_id=delivery.id)


@hooks_router.get("/{endpoint_id}/deliveries", response_model=Page[DeliveryOut])
async def list_deliveries(
    endpoint_id: str,
    session: SessionDep,
    user: AdminDep,
    status_filter: Annotated[
        str | None, Query(alias="status", pattern="^(pending|delivered|failed)$")
    ] = None,
    limit: LimitQ = None,
    cursor: CursorQ = None,
) -> Page[DeliveryOut]:
    await _endpoint(session, user.org_id, endpoint_id)
    query = sa.select(WebhookDelivery).where(
        WebhookDelivery.endpoint_id == endpoint_id, WebhookDelivery.org_id == user.org_id
    )
    if status_filter:
        query = query.where(WebhookDelivery.status == status_filter)
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=WebhookDelivery.created_at,
        id_col=WebhookDelivery.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={"status": status_filter, "endpoint": endpoint_id},
    )
    return Page[DeliveryOut](
        items=[
            DeliveryOut(
                id=d.id,
                endpoint_id=d.endpoint_id,
                event_type=d.event_type,
                status=d.status,
                attempts=d.attempts,
                next_attempt_at=d.next_attempt_at,
                last_status_code=d.last_status_code,
                last_error=d.last_error,
                delivered_at=d.delivered_at,
                created_at=d.created_at,
            )
            for (d,) in rows
        ],
        next_cursor=next_cursor,
    )
