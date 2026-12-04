"""Custom detectors from examples (P6-08).

Behind ``feature.custom_detectors`` (404 while off) and ADMIN. Validation also needs
``feature.eval_harness`` because it runs the evaluation harness. A detector is tenant scoped, is
published only after an evaluation run meets the thresholds and an admin confirms, and is then
listed as a tenant-only preset. Identity and biometric detectors are rejected.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import Field
from visionpilot_core.schema import CamelModel

from ..deps import AdminDep, ClientIpDep, SessionDep, require_flag
from ..models import CustomDetector, DetectorExample, Organization
from ..pagination import Page, paginate
from ..services import audit
from ..services import evaluation as ev
from ..services.flags import EvalContext
from .eval_harness import RunOut, _run_out, enforce_run_limits, meter_run

router = APIRouter(
    prefix="/detectors",
    tags=["custom-detectors"],
    dependencies=[Depends(require_flag(ev.DETECTOR_FLAG))],
)


class DetectorIn(CamelModel):
    name: Annotated[str, Field(min_length=1, max_length=200)]
    prompt: Annotated[str, Field(min_length=1, max_length=1000)]
    threshold: Annotated[float, Field(ge=0, le=1)] = 0.3


class DetectorPatch(CamelModel):
    name: Annotated[str | None, Field(min_length=1, max_length=200)] = None
    prompt: Annotated[str | None, Field(min_length=1, max_length=1000)] = None
    threshold: Annotated[float | None, Field(ge=0, le=1)] = None


class ExampleIn(CamelModel):
    label: Annotated[str, Field(max_length=16)]
    description: Annotated[str, Field(min_length=1, max_length=1000)]


class ValidateIn(CamelModel):
    eval_set_id: Annotated[str, Field(min_length=1, max_length=32)]


class PublishIn(CamelModel):
    confirm: bool = False


class DetectorOut(CamelModel):
    id: str
    name: str
    prompt: str
    threshold: float
    status: str
    revision: int
    last_run_id: str | None
    positive_examples: int
    negative_examples: int
    published_by: str | None
    published_at: datetime | None
    created_by: str | None
    created_at: datetime


class ExampleOut(CamelModel):
    id: str
    label: str
    description: str
    created_at: datetime


def _http(exc: ev.EvalError) -> HTTPException:
    return HTTPException(exc.status, exc.detail)


async def _out(session: SessionDep, row: CustomDetector) -> DetectorOut:
    counts = dict(
        (
            await session.execute(
                sa.select(DetectorExample.label, sa.func.count(DetectorExample.id))
                .where(DetectorExample.org_id == row.org_id, DetectorExample.detector_id == row.id)
                .group_by(DetectorExample.label)
            )
        ).all()
    )
    return DetectorOut(
        id=row.id,
        name=row.name,
        prompt=row.prompt,
        threshold=row.threshold,
        status=row.status,
        revision=row.revision,
        last_run_id=row.last_run_id,
        positive_examples=counts.get("positive", 0),
        negative_examples=counts.get("negative", 0),
        published_by=row.published_by,
        published_at=row.published_at,
        created_by=row.created_by,
        created_at=row.created_at,
    )


@router.post("", response_model=DetectorOut, status_code=status.HTTP_201_CREATED)
async def create_detector(
    body: DetectorIn, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> DetectorOut:
    try:
        row = await ev.create_detector(
            session, user.org_id, user.id, body.name, body.prompt, body.threshold
        )
    except ev.EvalError as exc:
        await session.rollback()
        raise _http(exc) from None
    await audit.record(
        session,
        action="custom_detector.created",
        target_type="custom_detector",
        target_id=row.id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
    )
    await session.commit()
    return await _out(session, row)


@router.get("", response_model=Page[DetectorOut])
async def list_detectors(
    session: SessionDep,
    user: AdminDep,
    status_filter: Annotated[str | None, Query(alias="status")] = None,
    limit: Annotated[int | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[DetectorOut]:
    query = sa.select(CustomDetector).where(CustomDetector.org_id == user.org_id)
    if status_filter:
        query = query.where(CustomDetector.status == status_filter)
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=CustomDetector.created_at,
        id_col=CustomDetector.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={"org": user.org_id, "status": status_filter},
    )
    return Page[DetectorOut](
        items=[await _out(session, r[0]) for r in rows], next_cursor=next_cursor
    )


@router.get("/presets", response_model=Page[dict[str, Any]])
async def tenant_presets(
    session: SessionDep,
    user: AdminDep,
    limit: Annotated[int | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[dict[str, Any]]:
    """Published detectors of this organisation, offered as tenant-only presets."""
    query = sa.select(CustomDetector).where(
        CustomDetector.org_id == user.org_id, CustomDetector.status == "published"
    )
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=CustomDetector.created_at,
        id_col=CustomDetector.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={"org": user.org_id, "published": "1"},
    )
    return Page[dict[str, Any]](
        items=[ev.preset_descriptor(r[0]) for r in rows], next_cursor=next_cursor
    )


@router.get("/{detector_id}", response_model=DetectorOut)
async def get_detector(detector_id: str, session: SessionDep, user: AdminDep) -> DetectorOut:
    try:
        return await _out(session, await ev.get_detector(session, user.org_id, detector_id))
    except ev.EvalError as exc:
        raise _http(exc) from None


@router.patch("/{detector_id}", response_model=DetectorOut)
async def patch_detector(
    detector_id: str, body: DetectorPatch, session: SessionDep, user: AdminDep
) -> DetectorOut:
    try:
        row = await ev.get_detector(session, user.org_id, detector_id)
        await ev.update_detector(row, name=body.name, prompt=body.prompt, threshold=body.threshold)
    except ev.EvalError as exc:
        await session.rollback()
        raise _http(exc) from None
    await session.commit()
    return await _out(session, row)


@router.delete("/{detector_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_detector(
    detector_id: str, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> Response:
    try:
        row = await ev.get_detector(session, user.org_id, detector_id)
    except ev.EvalError as exc:
        raise _http(exc) from None
    await session.delete(row)
    await audit.record(
        session,
        action="custom_detector.deleted",
        target_type="custom_detector",
        target_id=detector_id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
    )
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{detector_id}/examples", response_model=ExampleOut, status_code=status.HTTP_201_CREATED
)
async def add_example(
    detector_id: str, body: ExampleIn, session: SessionDep, user: AdminDep
) -> ExampleOut:
    try:
        det = await ev.get_detector(session, user.org_id, detector_id)
        row = await ev.add_example(session, user.org_id, det, body.label, body.description)
    except ev.EvalError as exc:
        await session.rollback()
        raise _http(exc) from None
    await session.commit()
    return ExampleOut(
        id=row.id, label=row.label, description=row.description, created_at=row.created_at
    )


@router.get("/{detector_id}/examples", response_model=Page[ExampleOut])
async def list_examples(
    detector_id: str,
    session: SessionDep,
    user: AdminDep,
    limit: Annotated[int | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[ExampleOut]:
    try:
        await ev.get_detector(session, user.org_id, detector_id)
    except ev.EvalError as exc:
        raise _http(exc) from None
    query = sa.select(DetectorExample).where(
        DetectorExample.org_id == user.org_id, DetectorExample.detector_id == detector_id
    )
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=DetectorExample.created_at,
        id_col=DetectorExample.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={"org": user.org_id, "detector": detector_id},
    )
    return Page[ExampleOut](
        items=[
            ExampleOut(
                id=r[0].id,
                label=r[0].label,
                description=r[0].description,
                created_at=r[0].created_at,
            )
            for r in rows
        ],
        next_cursor=next_cursor,
    )


@router.delete("/{detector_id}/examples/{example_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_example(
    detector_id: str, example_id: str, session: SessionDep, user: AdminDep
) -> Response:
    try:
        det = await ev.get_detector(session, user.org_id, detector_id)
        await ev.remove_example(session, user.org_id, det, example_id)
    except ev.EvalError as exc:
        await session.rollback()
        raise _http(exc) from None
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{detector_id}/validate", response_model=RunOut, status_code=status.HTTP_201_CREATED)
async def validate_detector(
    detector_id: str,
    body: ValidateIn,
    request: Request,
    session: SessionDep,
    user: AdminDep,
) -> RunOut:
    plan = (
        await session.execute(sa.select(Organization.plan).where(Organization.id == user.org_id))
    ).scalar_one_or_none()
    ctx = EvalContext(user_id=user.id, org_id=user.org_id, plan=plan)
    if not await request.app.state.flags.is_enabled(session, ev.EVAL_FLAG, ctx):
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Validation needs feature.eval_harness to be enabled"
        )
    await enforce_run_limits(request, session, user.org_id)
    try:
        det = await ev.get_detector(session, user.org_id, detector_id)
        eval_set = await ev.get_set(session, user.org_id, body.eval_set_id)
        run = await ev.validate_detector(
            session, user.org_id, user.id, det, eval_set, ev.get_judge()
        )
    except ev.EvalError as exc:
        await session.rollback()
        raise _http(exc) from None
    await session.commit()
    await meter_run(request, user.org_id)
    return _run_out(run)


@router.post("/{detector_id}/publish", response_model=DetectorOut)
async def publish_detector(
    detector_id: str, body: PublishIn, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> DetectorOut:
    try:
        det = await ev.get_detector(session, user.org_id, detector_id)
        await ev.publish_detector(session, user.org_id, user.id, det, confirm=body.confirm, ip=ip)
    except ev.EvalError as exc:
        await session.rollback()
        raise _http(exc) from None
    await session.commit()
    return await _out(session, det)


@router.post("/{detector_id}/unpublish", response_model=DetectorOut)
async def unpublish_detector(
    detector_id: str, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> DetectorOut:
    try:
        det = await ev.get_detector(session, user.org_id, detector_id)
    except ev.EvalError as exc:
        raise _http(exc) from None
    if det.status != "published":
        raise HTTPException(status.HTTP_409_CONFLICT, "Detector is not published")
    det.status = "validated"
    det.published_by = None
    det.published_at = None
    await audit.record(
        session,
        action="custom_detector.unpublished",
        target_type="custom_detector",
        target_id=det.id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
    )
    await session.commit()
    return await _out(session, det)
