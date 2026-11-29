"""Camera offline and tamper alerts, newest first.

Behind ``feature.camera_offline_alerts`` (OFFLINE, RECOVERED) and ``feature.tamper_alerts``
(BLOCKED_LENS, MOVED, TAMPER_CLEARED). Each flag exposes only its own kinds; 404 while both are off.
Members can read their organisation's alerts. Rows are created by the offline sweep and the
camera health consumer, never by a request.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from visionpilot_core.enums import AlertSeverity, CameraAlertKind
from visionpilot_core.schema import CamelModel

from ..deps import CurrentUserDep, SessionDep, require_member
from ..models import CameraAlert, CameraSource
from ..pagination import Page, paginate
from ..services.camera_health import OFFLINE_FLAG, TAMPER_FLAG
from ..services.camera_sources import flag_on

router = APIRouter(
    prefix="/camera-alerts",
    tags=["camera-alerts"],
    dependencies=[Depends(require_member)],
)


class CameraAlertOut(CamelModel):
    id: str
    source_id: str
    source_name: str | None
    kind: CameraAlertKind
    severity: AlertSeverity
    summary: str
    detail: dict
    created_at: datetime
    resolved_at: datetime | None


@router.get("", response_model=Page[CameraAlertOut])
async def list_alerts(
    request: Request,
    session: SessionDep,
    user: CurrentUserDep,
    source_id: Annotated[str | None, Query(alias="sourceId", max_length=32)] = None,
    kind: Annotated[CameraAlertKind | None, Query()] = None,
    open_only: Annotated[bool, Query(alias="openOnly")] = False,
    limit: Annotated[int | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[CameraAlertOut]:
    flags = request.app.state.flags
    kinds: list[CameraAlertKind] = []
    if await flag_on(flags, session, user.org_id, user.id, OFFLINE_FLAG):
        kinds += [CameraAlertKind.OFFLINE, CameraAlertKind.RECOVERED]
    if await flag_on(flags, session, user.org_id, user.id, TAMPER_FLAG):
        kinds += [
            CameraAlertKind.BLOCKED_LENS,
            CameraAlertKind.MOVED,
            CameraAlertKind.TAMPER_CLEARED,
        ]
    if not kinds or (kind is not None and kind not in kinds):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    query = (
        sa.select(CameraAlert, CameraSource.name)
        .join(CameraSource, CameraSource.id == CameraAlert.source_id)
        .where(CameraAlert.org_id == user.org_id, CameraAlert.kind.in_(kinds))
    )
    if source_id:
        query = query.where(CameraAlert.source_id == source_id)
    if kind:
        query = query.where(CameraAlert.kind == kind)
    if open_only:
        query = query.where(CameraAlert.resolved_at.is_(None))
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=CameraAlert.created_at,
        id_col=CameraAlert.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={
            "source": source_id,
            "kind": kind.value if kind else None,
            "open": open_only or None,
        },
    )
    return Page[CameraAlertOut](
        items=[
            CameraAlertOut(
                id=r[0].id,
                source_id=r[0].source_id,
                source_name=r[1],
                kind=r[0].kind,
                severity=r[0].severity,
                summary=r[0].summary,
                detail=r[0].detail or {},
                created_at=r[0].created_at,
                resolved_at=r[0].resolved_at,
            )
            for r in rows
        ],
        next_cursor=next_cursor,
    )
