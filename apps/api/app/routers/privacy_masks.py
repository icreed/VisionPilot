"""Cloud-managed privacy masks (P5-24). Ingest applies them before analysis and storage.

The editor works in normalised 0..1 coordinates, the same space as the on-site connector's mask
file, and ``GET ...?format=connector`` returns the polygons in that file's shape so a site can
copy them over. Editing needs the ADMIN role and ``feature.privacy_masking``. Masks that already
exist keep applying if the flag is turned off (see ``TriggerCache.publish_source``).
"""

from __future__ import annotations

from typing import Annotated, Literal

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import Field
from visionpilot_core.schema import CamelModel

from ..deps import AdminDep, ClientIpDep, SessionDep, require_admin, require_flag
from ..models import CameraSource, PrivacyMask
from ..pagination import Page, paginate
from ..services import audit
from .sources import _notify_ingest

MAX_MASKS = 20

router = APIRouter(
    prefix="/sources/{source_id}/masks",
    tags=["privacy"],
    dependencies=[Depends(require_admin), Depends(require_flag("feature.privacy_masking"))],
)


class PointIn(CamelModel):
    x: Annotated[float, Field(ge=0.0, le=1.0)]
    y: Annotated[float, Field(ge=0.0, le=1.0)]


class MaskIn(CamelModel):
    mode: Literal["black", "blur"] = "black"
    polygon: Annotated[list[PointIn], Field(min_length=3, max_length=64)]


class MaskSet(CamelModel):
    masks: Annotated[list[MaskIn], Field(max_length=MAX_MASKS)]


class MaskOut(CamelModel):
    id: str
    mode: str
    polygon: list[PointIn]


def _out(row: PrivacyMask) -> MaskOut:
    return MaskOut(
        id=row.id,
        mode=row.mode,
        polygon=[PointIn(x=p["x"], y=p["y"]) for p in (row.polygon or [])],
    )


async def _source(session: SessionDep, org_id: str, source_id: str) -> CameraSource:
    source = (
        await session.execute(
            sa.select(CameraSource).where(
                CameraSource.id == source_id, CameraSource.org_id == org_id
            )
        )
    ).scalar_one_or_none()
    if source is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Camera source not found")
    return source


@router.get("", response_model=Page[MaskOut])
async def list_masks(
    source_id: str,
    session: SessionDep,
    user: AdminDep,
    limit: Annotated[int | None, Query(ge=1, le=200)] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[MaskOut]:
    await _source(session, user.org_id, source_id)
    rows, next_cursor = await paginate(
        session,
        sa.select(PrivacyMask).where(
            PrivacyMask.source_id == source_id, PrivacyMask.org_id == user.org_id
        ),
        sort_col=PrivacyMask.created_at,
        id_col=PrivacyMask.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={"source": source_id},
    )
    return Page[MaskOut](items=[_out(r[0]) for r in rows], next_cursor=next_cursor)


@router.get("/connector-format")
async def connector_format(
    source_id: str, session: SessionDep, user: AdminDep
) -> dict[str, list[list[list[float]]]]:
    """Polygons as ``{"<source id>": [[[x, y], ...]]}``, the connector's mask file shape."""
    await _source(session, user.org_id, source_id)
    rows = (
        (
            await session.execute(
                sa.select(PrivacyMask)
                .where(PrivacyMask.source_id == source_id, PrivacyMask.org_id == user.org_id)
                .order_by(PrivacyMask.id)
            )
        )
        .scalars()
        .all()
    )
    return {source_id: [[[p["x"], p["y"]] for p in (r.polygon or [])] for r in rows]}


@router.put("", response_model=Page[MaskOut])
async def replace_masks(
    source_id: str,
    body: MaskSet,
    request: Request,
    session: SessionDep,
    user: AdminDep,
    ip: ClientIpDep,
) -> Page[MaskOut]:
    """Replace the camera's masks. Ingest restarts capture on the next bundle revision."""
    await _source(session, user.org_id, source_id)
    await session.execute(
        sa.delete(PrivacyMask).where(
            PrivacyMask.source_id == source_id, PrivacyMask.org_id == user.org_id
        )
    )
    created = []
    for mask in body.masks:
        row = PrivacyMask(
            org_id=user.org_id,
            source_id=source_id,
            mode=mask.mode,
            polygon=[{"x": p.x, "y": p.y} for p in mask.polygon],
        )
        session.add(row)
        created.append(row)
    await session.flush()
    await audit.record(
        session,
        action="privacy_masks.replaced",
        target_type="camera_source",
        target_id=source_id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
        metadata={"count": len(created)},
    )
    await session.commit()
    await _notify_ingest(request, "UPSERT", source_id, user.org_id)
    return Page[MaskOut](items=[_out(r) for r in created], next_cursor=None)
