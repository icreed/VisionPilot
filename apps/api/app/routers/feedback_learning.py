"""Feedback learning endpoints (P6-01 thresholds, P6-02 few-shot examples).

Reading is open to any signed-in user of the tenant. Changing, resetting, recomputing and
managing examples needs the ADMIN role. Every change is audited and nudges ingest so the next
bundle carries it. Lists use cursor pagination.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import Field
from visionpilot_core.schema import CamelModel

from ..deps import AdminDep, ClientIpDep, CurrentUserDep, SessionDep, require_flag
from ..models import (
    CameraSource,
    CameraThreshold,
    CameraThresholdHistory,
    FewshotExample,
)
from ..pagination import Page, paginate
from ..services import audit
from ..services import feedback_learning as fl
from .sources import _notify_ingest

thresholds_router = APIRouter(
    prefix="/sources/{source_id}/threshold",
    tags=["feedback-learning"],
    dependencies=[Depends(require_flag(fl.THRESHOLD_FLAG))],
)
fewshot_router = APIRouter(
    prefix="/sources/{source_id}/examples",
    tags=["feedback-learning"],
    dependencies=[Depends(require_flag(fl.FEWSHOT_FLAG))],
)


class ThresholdOut(CamelModel):
    source_id: str
    adjustment: float
    override: bool
    last_adjusted_at: datetime | None
    max_abs: float = fl.MAX_ABS
    min_samples: int = fl.MIN_SAMPLES


class ThresholdOverrideIn(CamelModel):
    adjustment: Annotated[float, Field(ge=-fl.MAX_ABS, le=fl.MAX_ABS)]


class HistoryOut(CamelModel):
    id: str
    old_adjustment: float
    new_adjustment: float
    reason: str
    true_positives: int
    false_positives: int
    actor_id: str | None
    created_at: datetime


class ExampleIn(CamelModel):
    event_id: str
    label: Literal["confirmed", "rejected"]


class ExampleOut(CamelModel):
    id: str
    event_id: str
    label: str
    description: str
    frame_key: str | None
    created_at: datetime


def _out(source_id: str, row: CameraThreshold | None) -> ThresholdOut:
    if row is None:
        return ThresholdOut(
            source_id=source_id, adjustment=0.0, override=False, last_adjusted_at=None
        )
    return ThresholdOut(
        source_id=source_id,
        adjustment=row.adjustment,
        override=row.override,
        last_adjusted_at=row.last_adjusted_at,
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


def _http(exc: fl.LearningError) -> HTTPException:
    return HTTPException(exc.status, exc.detail)


# ------------------------------------------------------------------ thresholds


@thresholds_router.get("", response_model=ThresholdOut)
async def get_threshold(source_id: str, session: SessionDep, user: CurrentUserDep) -> ThresholdOut:
    await _source(session, user.org_id, source_id)
    row = (
        await session.execute(
            sa.select(CameraThreshold).where(
                CameraThreshold.org_id == user.org_id, CameraThreshold.source_id == source_id
            )
        )
    ).scalar_one_or_none()
    return _out(source_id, row)


@thresholds_router.get("/history", response_model=Page[HistoryOut])
async def threshold_history(
    source_id: str,
    session: SessionDep,
    user: CurrentUserDep,
    limit: Annotated[int | None, Query(ge=1, le=200)] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[HistoryOut]:
    await _source(session, user.org_id, source_id)
    rows, next_cursor = await paginate(
        session,
        sa.select(CameraThresholdHistory).where(
            CameraThresholdHistory.org_id == user.org_id,
            CameraThresholdHistory.source_id == source_id,
        ),
        sort_col=CameraThresholdHistory.created_at,
        id_col=CameraThresholdHistory.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={"source": source_id},
    )
    return Page[HistoryOut](
        items=[
            HistoryOut(
                id=r[0].id,
                old_adjustment=r[0].old_adjustment,
                new_adjustment=r[0].new_adjustment,
                reason=r[0].reason,
                true_positives=r[0].true_positives,
                false_positives=r[0].false_positives,
                actor_id=r[0].actor_id,
                created_at=r[0].created_at,
            )
            for r in rows
        ],
        next_cursor=next_cursor,
    )


async def _commit_threshold(
    request: Request,
    session: SessionDep,
    user: AdminDep,
    ip: str | None,
    source_id: str,
    action: str,
    row: CameraThreshold,
) -> ThresholdOut:
    await audit.record(
        session,
        action=action,
        target_type="camera_source",
        target_id=source_id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
        metadata={"adjustment": row.adjustment, "override": row.override},
    )
    await session.commit()
    await _notify_ingest(request, "UPSERT", source_id, user.org_id)
    return _out(source_id, row)


@thresholds_router.put("", response_model=ThresholdOut)
async def override_threshold(
    source_id: str,
    body: ThresholdOverrideIn,
    request: Request,
    session: SessionDep,
    user: AdminDep,
    ip: ClientIpDep,
) -> ThresholdOut:
    """Set the offset by hand. Automatic changes stop until the camera is reset."""
    await _source(session, user.org_id, source_id)
    try:
        row = await fl.set_override(session, user.org_id, source_id, body.adjustment, user.id)
    except fl.LearningError as exc:
        raise _http(exc) from exc
    return await _commit_threshold(
        request, session, user, ip, source_id, "feedback_threshold.overridden", row
    )


@thresholds_router.delete("", response_model=ThresholdOut)
async def reset_threshold(
    source_id: str,
    request: Request,
    session: SessionDep,
    user: AdminDep,
    ip: ClientIpDep,
) -> ThresholdOut:
    await _source(session, user.org_id, source_id)
    row = await fl.reset(session, user.org_id, source_id, user.id)
    return await _commit_threshold(
        request, session, user, ip, source_id, "feedback_threshold.reset", row
    )


@thresholds_router.post("/recompute", response_model=ThresholdOut)
async def recompute_threshold(
    source_id: str,
    request: Request,
    session: SessionDep,
    user: AdminDep,
    ip: ClientIpDep,
) -> ThresholdOut:
    """Apply one automatic step now if the sample, interval and bound rules allow it."""
    await _source(session, user.org_id, source_id)
    row, changed = await fl.recompute(session, user.org_id, source_id)
    if not changed:
        await session.commit()
        return _out(source_id, row)
    return await _commit_threshold(
        request, session, user, ip, source_id, "feedback_threshold.adjusted", row
    )


# ------------------------------------------------------------------ examples


def _example_out(row: FewshotExample) -> ExampleOut:
    return ExampleOut(
        id=row.id,
        event_id=row.event_id,
        label=row.label,
        description=row.description,
        frame_key=row.frame_key,
        created_at=row.created_at,
    )


@fewshot_router.get("", response_model=Page[ExampleOut])
async def list_examples(
    source_id: str,
    session: SessionDep,
    user: CurrentUserDep,
    limit: Annotated[int | None, Query(ge=1, le=200)] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[ExampleOut]:
    await _source(session, user.org_id, source_id)
    rows, next_cursor = await paginate(
        session,
        sa.select(FewshotExample).where(
            FewshotExample.org_id == user.org_id, FewshotExample.source_id == source_id
        ),
        sort_col=FewshotExample.created_at,
        id_col=FewshotExample.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={"source": source_id},
    )
    return Page[ExampleOut](items=[_example_out(r[0]) for r in rows], next_cursor=next_cursor)


@fewshot_router.post("", response_model=ExampleOut, status_code=status.HTTP_201_CREATED)
async def add_example(
    source_id: str,
    body: ExampleIn,
    request: Request,
    session: SessionDep,
    user: AdminDep,
    ip: ClientIpDep,
) -> ExampleOut:
    await _source(session, user.org_id, source_id)
    try:
        row = await fl.add_example(
            session, user.org_id, source_id, body.event_id, body.label, user.id
        )
    except fl.LearningError as exc:
        raise _http(exc) from exc
    await audit.record(
        session,
        action="fewshot_example.added",
        target_type="camera_source",
        target_id=source_id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
        metadata={"eventId": body.event_id, "label": body.label},
    )
    await session.commit()
    await _notify_ingest(request, "UPSERT", source_id, user.org_id)
    return _example_out(row)


@fewshot_router.delete("/{example_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_example(
    source_id: str,
    example_id: str,
    request: Request,
    session: SessionDep,
    user: AdminDep,
    ip: ClientIpDep,
) -> Response:
    await _source(session, user.org_id, source_id)
    row = (
        await session.execute(
            sa.select(FewshotExample).where(
                FewshotExample.id == example_id,
                FewshotExample.org_id == user.org_id,
                FewshotExample.source_id == source_id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Example not found")
    await session.delete(row)
    await audit.record(
        session,
        action="fewshot_example.removed",
        target_type="camera_source",
        target_id=source_id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
        metadata={"exampleId": example_id},
    )
    await session.commit()
    await _notify_ingest(request, "UPSERT", source_id, user.org_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
