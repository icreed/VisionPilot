"""Platform-staff compliance tools: legal holds and deletion receipts (P5-22)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import Field
from visionpilot_core.schema import CamelModel

from ..deps import ClientIpDep, PlatformAdminDep, SessionDep, require_flag, require_platform_admin
from ..models import DeletionRequest, LegalHold, Organization
from ..pagination import Page, paginate
from ..services import audit

router = APIRouter(
    prefix="/admin/compliance",
    tags=["admin-compliance"],
    dependencies=[
        Depends(require_platform_admin),
        Depends(require_flag("feature.tenant_deletion")),
    ],
)

LimitQ = Annotated[int | None, Query(ge=1, le=200)]
CursorQ = Annotated[str | None, Query()]


class HoldOut(CamelModel):
    id: str
    org_id: str
    reason: str
    created_at: datetime
    released_at: datetime | None


class HoldIn(CamelModel):
    org_id: Annotated[str, Field(min_length=1, max_length=32)]
    reason: Annotated[str, Field(min_length=3, max_length=300)]


class DeletionAdminOut(CamelModel):
    id: str
    org_id: str
    status: str
    scheduled_for: datetime
    completed_at: datetime | None
    receipt: dict[str, Any]


def _hold(row: LegalHold) -> HoldOut:
    return HoldOut(
        id=row.id,
        org_id=row.org_id,
        reason=row.reason,
        created_at=row.created_at,
        released_at=row.released_at,
    )


@router.get("/legal-holds", response_model=Page[HoldOut])
async def list_holds(
    session: SessionDep,
    active: Annotated[bool | None, Query()] = None,
    org_id: Annotated[str | None, Query(alias="orgId")] = None,
    limit: LimitQ = None,
    cursor: CursorQ = None,
) -> Page[HoldOut]:
    query = sa.select(LegalHold)
    if active is True:
        query = query.where(LegalHold.released_at.is_(None))
    elif active is False:
        query = query.where(LegalHold.released_at.is_not(None))
    if org_id:
        query = query.where(LegalHold.org_id == org_id)
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=LegalHold.created_at,
        id_col=LegalHold.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={"active": active, "org": org_id},
    )
    return Page[HoldOut](items=[_hold(r[0]) for r in rows], next_cursor=next_cursor)


@router.post("/legal-holds", response_model=HoldOut, status_code=status.HTTP_201_CREATED)
async def place_hold(
    body: HoldIn, session: SessionDep, admin: PlatformAdminDep, ip: ClientIpDep
) -> HoldOut:
    org = (
        await session.execute(sa.select(Organization.id).where(Organization.id == body.org_id))
    ).scalar_one_or_none()
    if org is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Organisation not found")
    row = LegalHold(org_id=body.org_id, reason=body.reason, placed_by_id=admin.id)
    session.add(row)
    await session.flush()
    await audit.record(
        session,
        action="legal_hold.placed",
        target_type="organization",
        target_id=body.org_id,
        org_id=body.org_id,
        actor_id=admin.id,
        ip=ip,
        metadata={"holdId": row.id},
    )
    await session.commit()
    return _hold(row)


@router.delete("/legal-holds/{hold_id}", response_model=HoldOut)
async def release_hold(
    hold_id: str, session: SessionDep, admin: PlatformAdminDep, ip: ClientIpDep
) -> HoldOut:
    row = (
        await session.execute(sa.select(LegalHold).where(LegalHold.id == hold_id))
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    if row.released_at is None:
        row.released_at = datetime.now(UTC)
        row.released_by_id = admin.id
        await audit.record(
            session,
            action="legal_hold.released",
            target_type="organization",
            target_id=row.org_id,
            org_id=row.org_id,
            actor_id=admin.id,
            ip=ip,
            metadata={"holdId": row.id},
        )
    await session.commit()
    return _hold(row)


@router.get("/deletions", response_model=Page[DeletionAdminOut])
async def list_deletions(
    session: SessionDep,
    status_filter: Annotated[
        str | None, Query(alias="status", pattern="^(scheduled|cancelled|running|completed)$")
    ] = None,
    limit: LimitQ = None,
    cursor: CursorQ = None,
) -> Page[DeletionAdminOut]:
    """Deletion requests and, once done, their receipts."""
    query = sa.select(DeletionRequest)
    if status_filter:
        query = query.where(DeletionRequest.status == status_filter)
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=DeletionRequest.created_at,
        id_col=DeletionRequest.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={"status": status_filter},
    )
    return Page[DeletionAdminOut](
        items=[
            DeletionAdminOut(
                id=d.id,
                org_id=d.org_id,
                status=d.status,
                scheduled_for=d.scheduled_for,
                completed_at=d.completed_at,
                receipt=dict(d.receipt or {}),
            )
            for (d,) in rows
        ],
        next_cursor=next_cursor,
    )
