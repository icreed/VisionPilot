"""Alarm-monitoring integrations and forwards (P6-06).

Behind ``feature.alarm_monitoring`` (404 while off, default off) and ADMIN. VisionPilot is not a
monitoring center. It passes an alert that a person already verified to a third party that holds
the licence. A forward needs ``confirm: true`` from a signed-in admin on every request, only a
verified event is accepted, and nothing forwards by itself. Legal review is outstanding, see
docs/COMPLIANCE.md.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import Field
from visionpilot_core.schema import CamelModel

from ..deps import AdminDep, ClientIpDep, SessionDep, require_flag
from ..models import MonitoringForward, MonitoringIntegration
from ..pagination import Page, paginate
from ..services import alarm_monitoring as alarm
from ..services import audit, webhooks
from ..services.metering import ALARM_FORWARDS
from ..services.netguard import UnsafeUrl

router = APIRouter(
    prefix="/monitoring",
    tags=["alarm-monitoring"],
    dependencies=[Depends(require_flag(alarm.FLAG))],
)

LimitQ = Annotated[int | None, Query(ge=1, le=200)]
CursorQ = Annotated[str | None, Query()]
Format = Literal["json", "contact_id", "sia_dcs"]


class IntegrationIn(CamelModel):
    name: Annotated[str, Field(min_length=1, max_length=80)]
    format: Format
    url: Annotated[str, Field(min_length=8, max_length=500)]
    account: Annotated[str, Field(min_length=1, max_length=16)]


class IntegrationPatch(CamelModel):
    name: Annotated[str | None, Field(min_length=1, max_length=80)] = None
    url: Annotated[str | None, Field(min_length=8, max_length=500)] = None
    account: Annotated[str | None, Field(min_length=1, max_length=16)] = None
    enabled: bool | None = None


class IntegrationOut(CamelModel):
    id: str
    name: str
    format: str
    url: str
    account: str
    enabled: bool
    consecutive_failures: int
    disabled_reason: str | None
    created_at: datetime


class IntegrationCreated(IntegrationOut):
    #: Shown once. The receiver verifies ``X-VisionPilot-Signature`` with it.
    secret: str


class ForwardIn(CamelModel):
    integration_id: str
    event_id: str
    incident_id: str | None = None
    #: A person must confirm each forward.
    confirm: bool = False


class ForwardOut(CamelModel):
    id: str
    integration_id: str
    event_id: str
    incident_id: str | None
    status: str
    verified_via: str
    attempts: int
    last_status_code: int | None
    last_error: str | None
    next_attempt_at: datetime | None
    delivered_at: datetime | None
    requested_by: str | None
    created_at: datetime
    #: False when an earlier request for the same event and integration already exists.
    created: bool = True


def _http(exc: alarm.AlarmError) -> HTTPException:
    return HTTPException(exc.status, exc.detail)


def _out(row: MonitoringIntegration) -> dict:
    return {
        "id": row.id,
        "name": row.name,
        "format": row.format,
        "url": row.url,
        "account": row.account,
        "enabled": row.enabled,
        "consecutive_failures": row.consecutive_failures,
        "disabled_reason": row.disabled_reason,
        "created_at": row.created_at,
    }


def _fwd(row: MonitoringForward, created: bool = True) -> ForwardOut:
    return ForwardOut(
        id=row.id,
        integration_id=row.integration_id,
        event_id=row.event_id,
        incident_id=row.incident_id,
        status=row.status,
        verified_via=row.verified_via,
        attempts=row.attempts,
        last_status_code=row.last_status_code,
        last_error=row.last_error,
        next_attempt_at=row.next_attempt_at,
        delivered_at=row.delivered_at,
        requested_by=row.requested_by,
        created_at=row.created_at,
        created=created,
    )


async def _checked_url(url: str) -> str:
    try:
        await webhooks.validate_url(url)
    except UnsafeUrl as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, f"URL is not allowed: {exc}"
        ) from None
    return url


async def _load(session: SessionDep, org_id: str, integration_id: str) -> MonitoringIntegration:
    try:
        return await alarm.get_integration(session, org_id, integration_id)
    except alarm.AlarmError as exc:
        raise _http(exc) from None


@router.post("/integrations", response_model=IntegrationCreated, status_code=201)
async def create_integration(
    body: IntegrationIn, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> IntegrationCreated:
    count = (
        await session.execute(
            sa.select(sa.func.count(MonitoringIntegration.id)).where(
                MonitoringIntegration.org_id == user.org_id
            )
        )
    ).scalar_one()
    if count >= alarm.MAX_INTEGRATIONS:
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"At most {alarm.MAX_INTEGRATIONS} integrations"
        )
    try:
        account = alarm.check_account(body.format, body.account)
    except alarm.AlarmError as exc:
        raise _http(exc) from None
    await _checked_url(body.url)
    secret = webhooks.new_secret()
    # Created switched off: an admin turns it on deliberately after checking the receiver.
    row = MonitoringIntegration(
        org_id=user.org_id,
        name=body.name.strip(),
        format=body.format,
        url=body.url,
        secret_encrypted=webhooks.seal(secret),
        account=account,
        enabled=False,
        created_by=user.id,
    )
    session.add(row)
    await session.flush()
    await audit.record(
        session,
        action="monitoring_integration.created",
        target_type="monitoring_integration",
        target_id=row.id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
        metadata={"format": body.format},
    )
    await session.commit()
    return IntegrationCreated(**_out(row), secret=secret)


@router.get("/integrations", response_model=Page[IntegrationOut])
async def list_integrations(
    session: SessionDep, user: AdminDep, limit: LimitQ = None, cursor: CursorQ = None
) -> Page[IntegrationOut]:
    rows, next_cursor = await paginate(
        session,
        sa.select(MonitoringIntegration).where(MonitoringIntegration.org_id == user.org_id),
        sort_col=MonitoringIntegration.created_at,
        id_col=MonitoringIntegration.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={"org": user.org_id},
    )
    return Page[IntegrationOut](
        items=[IntegrationOut(**_out(r[0])) for r in rows], next_cursor=next_cursor
    )


@router.patch("/integrations/{integration_id}", response_model=IntegrationOut)
async def update_integration(
    integration_id: str,
    body: IntegrationPatch,
    session: SessionDep,
    user: AdminDep,
    ip: ClientIpDep,
) -> IntegrationOut:
    row = await _load(session, user.org_id, integration_id)
    if body.url is not None:
        row.url = await _checked_url(body.url)
    if body.account is not None:
        try:
            row.account = alarm.check_account(row.format, body.account)
        except alarm.AlarmError as exc:
            raise _http(exc) from None
    if body.name is not None:
        row.name = body.name.strip()
    if body.enabled is not None:
        row.enabled = body.enabled
        row.disabled_reason = None if body.enabled else "Switched off by an admin"
        if body.enabled:
            row.consecutive_failures = 0
    await audit.record(
        session,
        action="monitoring_integration.updated",
        target_type="monitoring_integration",
        target_id=row.id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
        metadata={"enabled": row.enabled},
    )
    await session.commit()
    return IntegrationOut(**_out(row))


@router.post("/integrations/{integration_id}/rotate-secret", response_model=IntegrationCreated)
async def rotate_secret(
    integration_id: str, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> IntegrationCreated:
    row = await _load(session, user.org_id, integration_id)
    secret = webhooks.new_secret()
    row.secret_encrypted = webhooks.seal(secret)
    await audit.record(
        session,
        action="monitoring_integration.secret_rotated",
        target_type="monitoring_integration",
        target_id=row.id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
    )
    await session.commit()
    return IntegrationCreated(**_out(row), secret=secret)


@router.delete("/integrations/{integration_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_integration(
    integration_id: str, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> Response:
    row = await _load(session, user.org_id, integration_id)
    await session.execute(
        sa.delete(MonitoringForward).where(MonitoringForward.integration_id == row.id)
    )
    await session.delete(row)
    await audit.record(
        session,
        action="monitoring_integration.deleted",
        target_type="monitoring_integration",
        target_id=integration_id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
    )
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/forwards", response_model=ForwardOut, status_code=status.HTTP_202_ACCEPTED)
async def request_forward(
    body: ForwardIn, request: Request, session: SessionDep, user: AdminDep
) -> ForwardOut:
    if not body.confirm:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "A person must confirm each forward to a monitoring service (confirm: true)",
        )
    integration = await _load(session, user.org_id, body.integration_id)
    decision = await request.app.state.rate_limiter.check(
        f"alarm-forward:{user.org_id}", alarm.FORWARDS_PER_HOUR, 3600.0, fail_closed=True
    )
    if not decision.allowed:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Too many forwards. Try again later.",
            headers={"Retry-After": str(decision.retry_after or 60)},
        )
    quotas = getattr(request.app.state, "quotas", None)
    if quotas is not None:
        await quotas.enforce(session, user.org_id, ALARM_FORWARDS, add=1)
    try:
        row, created = await alarm.request_forward(
            session,
            user.org_id,
            user.id,
            integration,
            body.event_id,
            body.incident_id,
            flags=request.app.state.flags,
        )
    except alarm.AlarmError as exc:
        await session.rollback()
        raise _http(exc) from None
    await session.commit()
    if created:
        accounting = getattr(request.app.state, "accounting", None)
        if accounting is not None:
            await accounting.meter.incr(user.org_id, ALARM_FORWARDS, 1)
    return _fwd(row, created)


@router.get("/forwards", response_model=Page[ForwardOut])
async def list_forwards(
    session: SessionDep,
    user: AdminDep,
    event_id: Annotated[str | None, Query(alias="eventId")] = None,
    status_filter: Annotated[str | None, Query(alias="status")] = None,
    limit: LimitQ = None,
    cursor: CursorQ = None,
) -> Page[ForwardOut]:
    query = sa.select(MonitoringForward).where(MonitoringForward.org_id == user.org_id)
    if event_id:
        query = query.where(MonitoringForward.event_id == event_id)
    if status_filter:
        query = query.where(MonitoringForward.status == status_filter)
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=MonitoringForward.created_at,
        id_col=MonitoringForward.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={"org": user.org_id, "event": event_id, "status": status_filter},
    )
    return Page[ForwardOut](items=[_fwd(r[0]) for r in rows], next_cursor=next_cursor)


@router.get("/forwards/{forward_id}", response_model=ForwardOut)
async def get_forward(forward_id: str, session: SessionDep, user: AdminDep) -> ForwardOut:
    row = (
        await session.execute(
            sa.select(MonitoringForward).where(
                MonitoringForward.id == forward_id, MonitoringForward.org_id == user.org_id
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Forward not found")
    return _fwd(row)
