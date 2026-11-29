"""Per-area admin activity views (X-15), with audited CSV export (X-16).

Each area lists metadata only (no stream URLs, secrets, token hashes or content) with search,
filters and cursor pagination ``{items, nextCursor}``. Platform staff of any role can read and
export. Admin actions (disable, revoke, reset) need ``PLATFORM_ADMIN``, a written reason, and
write an audit row naming the actor, the tenant and the old and new value.

Gated by ``feature.admin_activity_views``. CSV export is gated separately by
``feature.admin_csv_export``, is capped at ``EXPORT_MAX_ROWS`` rows, neutralises spreadsheet
formulas, and writes an ``admin.export`` audit row with the view, filters and row count.
"""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import Field
from visionpilot_core.enums import DeviceStatus, SourceStatus
from visionpilot_core.schema import CamelModel

from ..deps import (
    ClientIpDep,
    PlatformAdminDep,
    PlatformStaffDep,
    SessionDep,
    UserAgentDep,
    require_flag,
    require_platform_staff,
)
from ..models import (
    ApiKey,
    AuditLog,
    CameraSource,
    Device,
    RecoveryCode,
    RefreshToken,
    Trigger,
    User,
    WebhookEndpoint,
)
from ..pagination import Page, paginate
from ..schemas import OkResponse
from ..services import accounts, audit
from ..services.flags import FlagService

VIEWS_FLAG = "feature.admin_activity_views"
EXPORT_FLAG = "feature.admin_csv_export"
EXPORT_MAX_ROWS = 5000

router = APIRouter(
    prefix="/admin/views",
    tags=["admin"],
    dependencies=[Depends(require_flag(VIEWS_FLAG)), Depends(require_platform_staff)],
)

LimitQ = Annotated[int | None, Query(description="Page size, default 50, max 200")]
CursorQ = Annotated[str | None, Query()]


class ViewRow(CamelModel):
    id: str
    org_id: str | None
    name: str
    status: str
    created_at: datetime
    last_activity_at: datetime | None
    detail: dict[str, Any]


class ActionBody(CamelModel):
    reason: Annotated[str, Field(min_length=3, max_length=500)]


def _like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@dataclass(frozen=True)
class Area:
    """One view. ``select`` returns rows whose first element is the entity."""

    select: Callable[[], sa.Select]
    entity: Any
    org_col: Any
    search_cols: tuple[Any, ...]
    status_col: Any | None
    to_row: Callable[[Any], ViewRow]


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _camera_row(r: Any) -> ViewRow:
    c: CameraSource = r[0]
    return ViewRow(
        id=c.id,
        org_id=c.org_id,
        name=c.name,
        status=c.status.value,
        created_at=c.created_at,
        last_activity_at=getattr(c, "last_frame_at", None),
        detail={"kind": c.kind.value, "redactedUrl": c.redacted_url, "sampleFps": c.sample_fps},
    )


def _trigger_row(r: Any) -> ViewRow:
    t: Trigger = r[0]
    return ViewRow(
        id=t.id,
        org_id=t.org_id,
        name=t.name,
        status="enabled" if t.enabled else "disabled",
        created_at=t.created_at,
        last_activity_at=t.updated_at,
        detail={"presetId": t.preset_id, "sourceId": t.source_id, "cooldown": t.cooldown_seconds},
    )


def _device_row(r: Any) -> ViewRow:
    d: Device = r[0]
    return ViewRow(
        id=d.id,
        org_id=d.org_id,
        name=d.name,
        status=d.status.value,
        created_at=d.created_at,
        last_activity_at=d.last_seen_at,
        detail={"kind": d.kind.value, "firmwareVersion": d.firmware_version},
    )


def _key_row(r: Any) -> ViewRow:
    k: ApiKey = r[0]
    return ViewRow(
        id=k.id,
        org_id=k.org_id,
        name=k.name,
        status="revoked" if k.revoked_at else "active",
        created_at=k.created_at,
        last_activity_at=k.last_used_at,
        detail={"prefix": k.key_prefix},
    )


def _webhook_row(r: Any) -> ViewRow:
    w: WebhookEndpoint = r[0]
    return ViewRow(
        id=w.id,
        org_id=w.org_id,
        name=w.description or w.id,
        status="active" if w.active else "disabled",
        created_at=w.created_at,
        last_activity_at=w.updated_at,
        detail={
            "host": w.url.split("//", 1)[-1].split("/", 1)[0].split("@")[-1],
            "consecutiveFailures": w.consecutive_failures,
            "disabledReason": w.disabled_reason,
        },
    )


def _user_row(r: Any) -> ViewRow:
    u: User = r[0]
    return ViewRow(
        id=u.id,
        org_id=u.org_id,
        name=u.email,
        status="suspended" if u.is_suspended else ("active" if u.is_active else "inactive"),
        created_at=u.created_at,
        last_activity_at=u.last_login_at,
        detail={
            "role": u.role.value,
            "platformRole": u.platform_role.value,
            "twoFactor": u.totp_enabled_at is not None,
            "failedLogins": u.failed_login_count,
            "locked": u.locked_until is not None,
        },
    )


def _session_row(r: Any) -> ViewRow:
    t: RefreshToken = r[0]
    return ViewRow(
        id=t.id,
        org_id=r[2],
        name=r[1],
        status="revoked" if t.revoked_at else "active",
        created_at=t.created_at,
        last_activity_at=t.revoked_at,
        detail={"ip": t.ip, "userAgent": t.user_agent, "expiresAt": _iso(t.expires_at)},
    )


def _audit_row(r: Any) -> ViewRow:
    a: AuditLog = r[0]
    return ViewRow(
        id=a.id,
        org_id=a.org_id,
        name=a.action,
        status=a.target_type,
        created_at=a.created_at,
        last_activity_at=a.created_at,
        detail={"actorId": a.actor_id, "targetId": a.target_id, "requestId": a.request_id},
    )


AREAS: dict[str, Area] = {
    "users": Area(
        lambda: sa.select(User), User, User.org_id, (User.email, User.name), None, _user_row
    ),
    "sessions": Area(
        lambda: sa.select(RefreshToken, User.email, User.org_id).join(
            User, User.id == RefreshToken.user_id
        ),
        RefreshToken,
        User.org_id,
        (User.email,),
        None,
        _session_row,
    ),
    "cameras": Area(
        lambda: sa.select(CameraSource),
        CameraSource,
        CameraSource.org_id,
        (CameraSource.name, CameraSource.location),
        CameraSource.status,
        _camera_row,
    ),
    "triggers": Area(
        lambda: sa.select(Trigger), Trigger, Trigger.org_id, (Trigger.name,), None, _trigger_row
    ),
    "devices": Area(
        lambda: sa.select(Device),
        Device,
        Device.org_id,
        (Device.name,),
        Device.status,
        _device_row,
    ),
    "api-keys": Area(
        lambda: sa.select(ApiKey), ApiKey, ApiKey.org_id, (ApiKey.name,), None, _key_row
    ),
    "webhooks": Area(
        lambda: sa.select(WebhookEndpoint),
        WebhookEndpoint,
        WebhookEndpoint.org_id,
        (WebhookEndpoint.description, WebhookEndpoint.url),
        None,
        _webhook_row,
    ),
    "audit": Area(
        lambda: sa.select(AuditLog), AuditLog, AuditLog.org_id, (AuditLog.action,), None, _audit_row
    ),
}


def _area(name: str) -> Area:
    area = AREAS.get(name)
    if area is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown view")
    return area


def _build_query(
    area: Area, org_id: str | None, q: str | None, state: str | None, active: bool | None
) -> sa.Select:
    query = area.select()
    if org_id:
        query = query.where(area.org_col == org_id)
    if q:
        term = f"%{_like(q.strip().lower())}%"
        query = query.where(
            sa.or_(*(sa.func.lower(c).like(term, escape="\\") for c in area.search_cols))
        )
    if state and area.status_col is not None:
        query = query.where(area.status_col == state.upper())
    if active is not None and area.entity in (ApiKey, RefreshToken):
        revoked = area.entity.revoked_at
        query = query.where(revoked.is_(None) if active else revoked.is_not(None))
    return query


OrgQ = Annotated[str | None, Query(alias="orgId", max_length=32)]
SearchQ = Annotated[str | None, Query(max_length=100)]
StateQ = Annotated[str | None, Query(alias="status", max_length=32, pattern=r"^[A-Za-z_]+$")]


@router.get("/{area_name}", response_model=Page[ViewRow])
async def list_view(
    area_name: str,
    session: SessionDep,
    _: PlatformStaffDep,
    org_id: OrgQ = None,
    q: SearchQ = None,
    state: StateQ = None,
    active: bool | None = None,
    limit: LimitQ = None,
    cursor: CursorQ = None,
) -> Page[ViewRow]:
    area = _area(area_name)
    query = _build_query(area, org_id, q, state, active)
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=area.entity.created_at,
        id_col=area.entity.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={"a": area_name, "o": org_id, "q": q, "s": state, "act": active},
    )
    return Page[ViewRow](items=[area.to_row(r) for r in rows], next_cursor=next_cursor)


# ------------------------------------------------------------------ CSV export

_FORMULA_LEAD = ("=", "+", "-", "@", "\t", "\r")


def csv_cell(value: Any) -> str:
    """Render a value for CSV, defusing spreadsheet formulas (CSV injection)."""
    if value is None:
        return ""
    text = json.dumps(value, sort_keys=True) if isinstance(value, dict | list) else str(value)
    return "'" + text if text.startswith(_FORMULA_LEAD) else text


async def _export_enabled(request: Request, session: SessionDep, user: PlatformStaffDep) -> None:
    flags: FlagService = request.app.state.flags
    from ..services.flags import EvalContext

    if not await flags.is_enabled(session, EXPORT_FLAG, EvalContext(user_id=user.id)):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")


@router.get("/{area_name}/export.csv", dependencies=[Depends(_export_enabled)])
async def export_view(
    area_name: str,
    session: SessionDep,
    user: PlatformStaffDep,
    ip: ClientIpDep,
    agent: UserAgentDep,
    org_id: OrgQ = None,
    q: SearchQ = None,
    state: StateQ = None,
    active: bool | None = None,
) -> Response:
    area = _area(area_name)
    query = _build_query(area, org_id, q, state, active)
    query = query.order_by(area.entity.created_at.desc(), area.entity.id.desc()).limit(
        EXPORT_MAX_ROWS + 1
    )
    rows = (await session.execute(query)).all()
    truncated = len(rows) > EXPORT_MAX_ROWS
    rows = rows[:EXPORT_MAX_ROWS]

    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["id", "orgId", "name", "status", "createdAt", "lastActivityAt", "detail"])
    for r in rows:
        v = area.to_row(r)
        writer.writerow(
            [
                csv_cell(v.id),
                csv_cell(v.org_id),
                csv_cell(v.name),
                csv_cell(v.status),
                v.created_at.isoformat(),
                v.last_activity_at.isoformat() if v.last_activity_at else "",
                csv_cell(v.detail),
            ]
        )

    await audit.record(
        session,
        action="admin.export",
        target_type="admin_view",
        target_id=area_name,
        org_id=org_id,
        actor_id=user.id,
        ip=ip,
        user_agent=agent,
        metadata={
            "view": area_name,
            "filters": {"orgId": org_id, "q": q, "status": state, "active": active},
            "rows": len(rows),
            "truncated": truncated,
            "role": user.platform_role.value,
        },
    )
    await session.commit()
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return Response(
        content=out.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{area_name}-{stamp}.csv"',
            "X-Export-Truncated": "true" if truncated else "false",
        },
    )


# ------------------------------------------------------------------ admin actions


async def _load(session: SessionDep, model: Any, row_id: str) -> Any:
    row = await session.get(model, row_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    return row


async def _record(
    session: SessionDep,
    *,
    action: str,
    target_type: str,
    target_id: str,
    org_id: str | None,
    actor: PlatformAdminDep,
    ip: str | None,
    agent: str | None,
    old: dict[str, Any],
    new: dict[str, Any],
    reason: str,
    extra: dict[str, Any] | None = None,
) -> None:
    await audit.record(
        session,
        action=action,
        target_type=target_type,
        target_id=target_id,
        org_id=org_id,
        actor_id=actor.id,
        ip=ip,
        user_agent=agent,
        metadata={"old": old, "new": new, "reason": reason, **(extra or {})},
    )
    await session.commit()


@router.post("/cameras/{camera_id}/disable", response_model=OkResponse)
async def disable_camera(
    camera_id: str,
    body: ActionBody,
    session: SessionDep,
    actor: PlatformAdminDep,
    ip: ClientIpDep,
    agent: UserAgentDep,
) -> OkResponse:
    row: CameraSource = await _load(session, CameraSource, camera_id)
    old = row.status.value
    row.status = SourceStatus.DISABLED
    await _record(
        session, action="camera.admin_disabled", target_type="camera_source", target_id=row.id,
        org_id=row.org_id, actor=actor, ip=ip, agent=agent, old={"status": old},
        new={"status": "DISABLED"}, reason=body.reason,
    )  # fmt: skip
    return OkResponse()


@router.post("/triggers/{trigger_id}/disable", response_model=OkResponse)
async def disable_trigger(
    trigger_id: str,
    body: ActionBody,
    session: SessionDep,
    actor: PlatformAdminDep,
    ip: ClientIpDep,
    agent: UserAgentDep,
) -> OkResponse:
    row: Trigger = await _load(session, Trigger, trigger_id)
    old = row.enabled
    row.enabled = False
    await _record(
        session, action="trigger.admin_disabled", target_type="trigger", target_id=row.id,
        org_id=row.org_id, actor=actor, ip=ip, agent=agent, old={"enabled": old},
        new={"enabled": False}, reason=body.reason,
    )  # fmt: skip
    return OkResponse()


@router.post("/devices/{device_id}/revoke", response_model=OkResponse)
async def revoke_device(
    device_id: str,
    body: ActionBody,
    request: Request,
    session: SessionDep,
    actor: PlatformAdminDep,
    ip: ClientIpDep,
    agent: UserAgentDep,
) -> OkResponse:
    from ..services import devices

    row: Device = await _load(session, Device, device_id)
    if row.status is DeviceStatus.REVOKED:
        return OkResponse()
    old = row.status.value
    failed = await devices.revoke_device(session, row)
    await _record(
        session, action="device.admin_revoked", target_type="device", target_id=row.id,
        org_id=row.org_id, actor=actor, ip=ip, agent=agent, old={"status": old},
        new={"status": "REVOKED"}, reason=body.reason, extra={"failedCommands": len(failed)},
    )  # fmt: skip
    sync = getattr(request.app.state, "broker_sync", None)
    if sync is not None:
        await sync.announce()
    return OkResponse()


@router.post("/api-keys/{key_id}/revoke", response_model=OkResponse)
async def revoke_api_key(
    key_id: str,
    body: ActionBody,
    session: SessionDep,
    actor: PlatformAdminDep,
    ip: ClientIpDep,
    agent: UserAgentDep,
) -> OkResponse:
    row: ApiKey = await _load(session, ApiKey, key_id)
    if row.revoked_at is not None:
        return OkResponse()
    row.revoked_at = datetime.now(UTC)
    await _record(
        session, action="api_key.admin_revoked", target_type="api_key", target_id=row.id,
        org_id=row.org_id, actor=actor, ip=ip, agent=agent, old={"revoked": False},
        new={"revoked": True}, reason=body.reason,
    )  # fmt: skip
    return OkResponse()


@router.post("/webhooks/{endpoint_id}/disable", response_model=OkResponse)
async def disable_webhook(
    endpoint_id: str,
    body: ActionBody,
    session: SessionDep,
    actor: PlatformAdminDep,
    ip: ClientIpDep,
    agent: UserAgentDep,
) -> OkResponse:
    row: WebhookEndpoint = await _load(session, WebhookEndpoint, endpoint_id)
    old = row.active
    row.active = False
    row.disabled_reason = f"admin: {body.reason}"[:200]
    await _record(
        session, action="webhook.admin_disabled", target_type="webhook_endpoint",
        target_id=row.id, org_id=row.org_id, actor=actor, ip=ip, agent=agent,
        old={"active": old}, new={"active": False}, reason=body.reason,
    )  # fmt: skip
    return OkResponse()


@router.post("/users/{user_id}/revoke-sessions", response_model=OkResponse)
async def revoke_user_sessions(
    user_id: str,
    body: ActionBody,
    session: SessionDep,
    actor: PlatformAdminDep,
    ip: ClientIpDep,
    agent: UserAgentDep,
) -> OkResponse:
    row: User = await _load(session, User, user_id)
    await accounts.revoke_all_sessions(session, row.id)
    await _record(
        session, action="user.admin_sessions_revoked", target_type="user", target_id=row.id,
        org_id=row.org_id, actor=actor, ip=ip, agent=agent, old={}, new={"sessions": "revoked"},
        reason=body.reason,
    )  # fmt: skip
    return OkResponse()


@router.post("/users/{user_id}/reset-2fa", response_model=OkResponse)
async def reset_user_two_factor(
    user_id: str,
    body: ActionBody,
    session: SessionDep,
    actor: PlatformAdminDep,
    ip: ClientIpDep,
    agent: UserAgentDep,
) -> OkResponse:
    row: User = await _load(session, User, user_id)
    if row.platform_role.value != "NONE" or row.id == actor.id:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "Staff and your own two-factor cannot be reset here"
        )
    was = row.totp_enabled_at is not None
    row.totp_enabled_at = None
    row.totp_secret_encrypted = None
    row.totp_last_step = None
    await session.execute(sa.delete(RecoveryCode).where(RecoveryCode.user_id == row.id))
    await accounts.revoke_all_sessions(session, row.id)
    await _record(
        session, action="user.admin_2fa_reset", target_type="user", target_id=row.id,
        org_id=row.org_id, actor=actor, ip=ip, agent=agent, old={"twoFactor": was},
        new={"twoFactor": False}, reason=body.reason,
    )  # fmt: skip
    return OkResponse()
