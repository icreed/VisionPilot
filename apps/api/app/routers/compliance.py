"""Tenant compliance: retention, data export, deletion, consent notices (P5-21 to P5-23, P5-30).

Each part sits behind its own flag. Export and retention need the ADMIN role; deletion needs the
OWNER and the owner's password.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import Field
from visionpilot_core.schema import CamelModel

from ..deps import (
    AdminDep,
    ClientIpDep,
    CurrentUserDep,
    SessionDep,
    get_storage,
    require_admin,
    require_flag,
    require_member,
    require_owner,
)
from ..models import CameraSource, DataExport, DeletionRequest, Organization, User
from ..pagination import Page, paginate
from ..security import verify_password
from ..services import accounts, audit, compliance
from ..services.flags import EvalContext

log = logging.getLogger(__name__)

LimitQ = Annotated[int | None, Query(ge=1, le=200)]
CursorQ = Annotated[str | None, Query()]

status_router = APIRouter(
    prefix="/compliance", tags=["compliance"], dependencies=[Depends(require_member)]
)
retention_router = APIRouter(
    prefix="/compliance/retention",
    tags=["compliance"],
    dependencies=[Depends(require_admin), Depends(require_flag("feature.retention_settings"))],
)
export_router = APIRouter(
    prefix="/compliance/exports",
    tags=["compliance"],
    dependencies=[Depends(require_admin), Depends(require_flag("feature.tenant_export"))],
)
deletion_router = APIRouter(
    prefix="/compliance/deletion",
    tags=["compliance"],
    dependencies=[Depends(require_owner), Depends(require_flag("feature.tenant_deletion"))],
)

SIGNAGE_TEXT = (
    "Video surveillance in operation. This area is monitored by cameras and AI analysis. "
    "Images may be recorded. Contact: [site operator]."
)


# ============================================================ status and consent


class ComplianceStatus(CamelModel):
    audio_enabled: bool
    face_recognition: bool
    consent_notices: bool
    signage_text: str
    notices: list[str]


@status_router.get("/status", response_model=ComplianceStatus)
async def compliance_status(
    request: Request, session: SessionDep, user: CurrentUserDep
) -> ComplianceStatus:
    """Facts the UI states to the operator. Audio capture and face recognition do not exist."""
    plan = (await session.execute(select_plan(user.org_id))).scalar_one_or_none()
    enabled = await request.app.state.flags.is_enabled(
        session,
        "feature.consent_notices",
        EvalContext(user_id=user.id, org_id=user.org_id, plan=plan),
    )
    return ComplianceStatus(
        audio_enabled=False,
        face_recognition=False,
        consent_notices=enabled,
        signage_text=SIGNAGE_TEXT,
        notices=[
            "You are responsible for lawful recording: post signage where cameras cover people "
            "and obtain consent where your law requires it.",
            "VisionPilot does not record audio and does not identify people by their faces.",
            "Do not point cameras at areas where people expect privacy, or mask those areas.",
        ],
    )


def select_plan(org_id: str) -> sa.Select:
    return sa.select(Organization.plan).where(Organization.id == org_id)


@status_router.post(
    "/consent-acknowledgement",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_flag("feature.consent_notices"))],
)
async def acknowledge_consent(session: SessionDep, user: AdminDep, ip: ClientIpDep) -> None:
    """Audit record that an admin accepted the recording and signage responsibilities."""
    await audit.record(
        session,
        action="compliance.consent_acknowledged",
        target_type="organization",
        target_id=user.org_id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
    )
    await session.commit()


# ============================================================ retention


class RetentionOut(CamelModel):
    media_days: int
    event_days: int
    min_days: int
    media_max_days: int
    event_max_days: int
    on_hold: bool


class RetentionIn(CamelModel):
    media_days: Annotated[int | None, Field(ge=1, le=3650)] = None
    event_days: Annotated[int | None, Field(ge=1, le=3650)] = None


class CameraRetentionOut(CamelModel):
    id: str
    name: str
    retention_days: int | None
    effective_days: int


class CameraRetentionIn(CamelModel):
    #: ``null`` removes the override.
    days: Annotated[int | None, Field(ge=1, le=3650)] = None


async def _retention_out(session: SessionDep, org: Organization) -> RetentionOut:
    bounds = await compliance.retention_bounds(session, org.id)
    return RetentionOut(
        media_days=org.media_retention_days,
        event_days=org.event_retention_days,
        min_days=bounds["minDays"],
        media_max_days=bounds["mediaMaxDays"],
        event_max_days=bounds["eventMaxDays"],
        on_hold=await compliance.active_hold(session, org.id) is not None,
    )


async def _org(session: SessionDep, org_id: str) -> Organization:
    return (
        await session.execute(sa.select(Organization).where(Organization.id == org_id))
    ).scalar_one()


@retention_router.get("", response_model=RetentionOut)
async def get_retention(session: SessionDep, user: AdminDep) -> RetentionOut:
    return await _retention_out(session, await _org(session, user.org_id))


@retention_router.put("", response_model=RetentionOut)
async def put_retention(
    body: RetentionIn, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> RetentionOut:
    org = await _org(session, user.org_id)
    before = org.media_retention_days
    try:
        await compliance.set_org_retention(
            session, org, media_days=body.media_days, event_days=body.event_days
        )
    except compliance.RetentionError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from None
    if org.media_retention_days < before:
        await compliance.shorten_media_expiry(
            session, org.id, source_id=None, days=org.media_retention_days
        )
    await audit.record(
        session,
        action="retention.org_updated",
        target_type="organization",
        target_id=org.id,
        org_id=org.id,
        actor_id=user.id,
        ip=ip,
        metadata={"mediaDays": org.media_retention_days, "eventDays": org.event_retention_days},
    )
    await session.commit()
    return await _retention_out(session, org)


@retention_router.get("/cameras", response_model=Page[CameraRetentionOut])
async def list_camera_retention(
    session: SessionDep, user: AdminDep, limit: LimitQ = None, cursor: CursorQ = None
) -> Page[CameraRetentionOut]:
    org = await _org(session, user.org_id)
    rows, next_cursor = await paginate(
        session,
        sa.select(CameraSource).where(CameraSource.org_id == user.org_id),
        sort_col=CameraSource.created_at,
        id_col=CameraSource.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
    )
    return Page[CameraRetentionOut](
        items=[
            CameraRetentionOut(
                id=c.id,
                name=c.name,
                retention_days=c.retention_days,
                effective_days=c.retention_days or org.media_retention_days,
            )
            for (c,) in rows
        ],
        next_cursor=next_cursor,
    )


@retention_router.put("/cameras/{source_id}", response_model=CameraRetentionOut)
async def put_camera_retention(
    source_id: str,
    body: CameraRetentionIn,
    session: SessionDep,
    user: AdminDep,
    ip: ClientIpDep,
) -> CameraRetentionOut:
    source = (
        await session.execute(
            sa.select(CameraSource).where(
                CameraSource.id == source_id, CameraSource.org_id == user.org_id
            )
        )
    ).scalar_one_or_none()
    if source is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    org = await _org(session, user.org_id)
    try:
        await compliance.set_camera_retention(session, source, body.days)
    except compliance.RetentionError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from None
    effective = source.retention_days or org.media_retention_days
    await compliance.shorten_media_expiry(session, org.id, source_id=source.id, days=effective)
    await audit.record(
        session,
        action="retention.camera_updated",
        target_type="camera_source",
        target_id=source.id,
        org_id=org.id,
        actor_id=user.id,
        ip=ip,
        metadata={"days": source.retention_days},
    )
    await session.commit()
    return CameraRetentionOut(
        id=source.id,
        name=source.name,
        retention_days=source.retention_days,
        effective_days=effective,
    )


# ============================================================ export


class ExportOut(CamelModel):
    id: str
    status: str
    size_bytes: int | None
    counts: dict[str, int]
    error: str | None
    created_at: datetime
    completed_at: datetime | None
    expires_at: datetime | None


class DownloadOut(CamelModel):
    url: str
    expires_at: datetime


def _export_out(e: DataExport) -> ExportOut:
    return ExportOut(
        id=e.id,
        status=e.status,
        size_bytes=e.size_bytes,
        counts={k: int(v) for k, v in (e.counts or {}).items()},
        error=e.error,
        created_at=e.created_at,
        completed_at=e.completed_at,
        expires_at=e.expires_at,
    )


@export_router.post("", response_model=ExportOut, status_code=status.HTTP_202_ACCEPTED)
async def create_export(session: SessionDep, user: AdminDep, ip: ClientIpDep) -> ExportOut:
    active = (
        await session.execute(
            sa.select(sa.func.count())
            .select_from(DataExport)
            .where(DataExport.org_id == user.org_id, DataExport.status.in_(("pending", "running")))
        )
    ).scalar_one()
    if active:
        raise HTTPException(status.HTTP_409_CONFLICT, "An export is already in progress")
    export = await compliance.create_export(session, user.org_id, user.id)
    await audit.record(
        session,
        action="export.requested",
        target_type="data_export",
        target_id=export.id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
    )
    await session.commit()
    return _export_out(export)


@export_router.get("", response_model=Page[ExportOut])
async def list_exports(
    session: SessionDep, user: AdminDep, limit: LimitQ = None, cursor: CursorQ = None
) -> Page[ExportOut]:
    rows, next_cursor = await paginate(
        session,
        sa.select(DataExport).where(DataExport.org_id == user.org_id),
        sort_col=DataExport.created_at,
        id_col=DataExport.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
    )
    return Page[ExportOut](items=[_export_out(r[0]) for r in rows], next_cursor=next_cursor)


@export_router.post("/{export_id}/download-link", response_model=DownloadOut)
async def download_link(
    export_id: str,
    request: Request,
    session: SessionDep,
    user: AdminDep,
    ip: ClientIpDep,
) -> DownloadOut:
    """A fresh signed link that lives for minutes. Each issue is audited."""
    export = (
        await session.execute(
            sa.select(DataExport).where(
                DataExport.id == export_id, DataExport.org_id == user.org_id
            )
        )
    ).scalar_one_or_none()
    if export is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    if export.status != "ready" or not export.storage_key:
        raise HTTPException(status.HTTP_409_CONFLICT, "The export is not ready")
    url, expires = await compliance.download_url(get_storage(request), export)
    await audit.record(
        session,
        action="export.download_link_issued",
        target_type="data_export",
        target_id=export.id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
    )
    await session.commit()
    return DownloadOut(url=url, expires_at=expires)


# ============================================================ deletion


class DeletionOut(CamelModel):
    status: str
    scheduled_for: datetime | None
    on_hold: bool
    grace_days: int


class DeletionIn(CamelModel):
    #: The organisation slug, typed by the owner.
    confirm: Annotated[str, Field(min_length=1, max_length=80)]
    password: Annotated[str, Field(min_length=1, max_length=200)]
    #: Authenticator or recovery code. Required when the owner has two-factor enrolled.
    code: Annotated[str | None, Field(max_length=16)] = None
    recovery_code: Annotated[str | None, Field(max_length=40)] = None


async def _deletion_out(session: SessionDep, org_id: str) -> DeletionOut:
    from ..config import get_settings

    pending = await compliance.pending_deletion(session, org_id)
    return DeletionOut(
        status="scheduled" if pending else "none",
        scheduled_for=pending.scheduled_for if pending else None,
        on_hold=await compliance.active_hold(session, org_id) is not None,
        grace_days=get_settings().DELETION_GRACE_DAYS,
    )


@deletion_router.get("", response_model=DeletionOut)
async def get_deletion(session: SessionDep, user: CurrentUserDep) -> DeletionOut:
    return await _deletion_out(session, user.org_id)


@deletion_router.post("", response_model=DeletionOut, status_code=status.HTTP_202_ACCEPTED)
async def schedule_deletion(
    body: DeletionIn, request: Request, session: SessionDep, user: CurrentUserDep, ip: ClientIpDep
) -> DeletionOut:
    """Schedule deletion after the grace period. Needs the owner's password, the org slug and,
    with two-factor enrolled, an authenticator or recovery code."""
    decision = await request.app.state.rate_limiter.check(f"tenant-deletion:{user.id}", 5, 3600.0)
    if not decision.allowed:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Too many attempts",
            headers={"Retry-After": str(decision.retry_after)},
        )
    org = await _org(session, user.org_id)
    account = (await session.execute(sa.select(User).where(User.id == user.id))).scalar_one()
    password_ok = verify_password(body.password, account.password_hash)
    if not password_ok or body.confirm != org.slug:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Confirmation did not match")
    if account.totp_enabled_at is not None and not await accounts.verify_second_factor(
        session, account, totp_code=body.code, recovery_code=body.recovery_code
    ):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Confirmation did not match")
    if await compliance.pending_deletion(session, org.id) is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Deletion is already scheduled")
    scheduled = await compliance.request_deletion(session, org.id, user.id)
    await audit.record(
        session,
        action="tenant.deletion_requested",
        target_type="organization",
        target_id=org.id,
        org_id=org.id,
        actor_id=user.id,
        ip=ip,
        metadata={"scheduledFor": scheduled.scheduled_for.isoformat()},
    )
    await session.commit()
    return await _deletion_out(session, org.id)


@deletion_router.delete("", response_model=DeletionOut)
async def cancel_deletion(
    session: SessionDep, user: CurrentUserDep, ip: ClientIpDep
) -> DeletionOut:
    pending = await compliance.pending_deletion(session, user.org_id)
    if pending is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No deletion is scheduled")
    await session.execute(
        sa.update(DeletionRequest)
        .where(DeletionRequest.id == pending.id, DeletionRequest.status == "scheduled")
        .values(status="cancelled")
    )
    await audit.record(
        session,
        action="tenant.deletion_cancelled",
        target_type="organization",
        target_id=user.org_id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
    )
    await session.commit()
    return await _deletion_out(session, user.org_id)
