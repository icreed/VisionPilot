"""Evaluation harness (P6-05).

Behind ``feature.eval_harness`` (404 while off) and ADMIN. Labelled sets, items and stored runs
are per organisation. Runs are rate limited, count against the ``eval_runs`` quota and are
metered. Lists use cursor pagination and return ``{items, nextCursor}``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import Field
from visionpilot_core.schema import CamelModel

from ..deps import AdminDep, ClientIpDep, SessionDep, require_flag
from ..models import EvalItem, EvalRun, EvalSet
from ..pagination import Page, paginate
from ..services import ai_controls, audit
from ..services import evaluation as ev
from ..services.metering import EVAL_RUNS

router = APIRouter(
    prefix="/eval",
    tags=["evaluation"],
    dependencies=[Depends(require_flag(ev.EVAL_FLAG))],
)


class ItemIn(CamelModel):
    description: Annotated[str, Field(min_length=1, max_length=1000)]
    expected: bool


class SetIn(CamelModel):
    name: Annotated[str, Field(min_length=1, max_length=200)]
    preset_id: Annotated[str, Field(min_length=1, max_length=64)]
    items: Annotated[list[ItemIn], Field(max_length=ev.MAX_ITEMS_PER_SET)] = []


class ItemsIn(CamelModel):
    items: Annotated[list[ItemIn], Field(min_length=1, max_length=ev.MAX_ITEMS_PER_SET)]


class RunIn(CamelModel):
    prompt: Annotated[str, Field(min_length=1, max_length=1000)]
    threshold: Annotated[float, Field(ge=0, le=1)] = 0.5


class SetOut(CamelModel):
    id: str
    name: str
    preset_id: str
    item_count: int
    created_by: str | None
    created_at: datetime


class ItemOut(CamelModel):
    id: str
    description: str
    expected: bool
    created_at: datetime


class RunOut(CamelModel):
    id: str
    set_id: str
    detector_id: str | None
    detector_revision: int | None
    preset_id: str
    prompt: str
    threshold: float
    judge: str
    metrics: dict[str, Any]
    passed: bool
    created_by: str | None
    created_at: datetime


def _run_out(row: EvalRun) -> RunOut:
    return RunOut(
        id=row.id,
        set_id=row.set_id,
        detector_id=row.detector_id,
        detector_revision=row.detector_revision,
        preset_id=row.preset_id,
        prompt=row.prompt,
        threshold=row.threshold,
        judge=row.judge,
        metrics=dict(row.metrics),
        passed=row.passed,
        created_by=row.created_by,
        created_at=row.created_at,
    )


def _http(exc: ev.EvalError) -> HTTPException:
    return HTTPException(exc.status, exc.detail)


async def _set_out(session: SessionDep, row: EvalSet) -> SetOut:
    return SetOut(
        id=row.id,
        name=row.name,
        preset_id=row.preset_id,
        item_count=await ev.item_count(session, row.org_id, row.id),
        created_by=row.created_by,
        created_at=row.created_at,
    )


@router.post("/sets", response_model=SetOut, status_code=status.HTTP_201_CREATED)
async def create_set(body: SetIn, session: SessionDep, user: AdminDep, ip: ClientIpDep) -> SetOut:
    try:
        row = await ev.create_set(session, user.org_id, user.id, body.name, body.preset_id)
        await ev.add_items(
            session, user.org_id, row, [(i.description, i.expected) for i in body.items]
        )
    except ev.EvalError as exc:
        await session.rollback()
        raise _http(exc) from None
    await audit.record(
        session,
        action="eval_set.created",
        target_type="eval_set",
        target_id=row.id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
    )
    await session.commit()
    return await _set_out(session, row)


@router.get("/sets", response_model=Page[SetOut])
async def list_sets(
    session: SessionDep,
    user: AdminDep,
    preset_id: Annotated[str | None, Query(alias="presetId")] = None,
    limit: Annotated[int | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[SetOut]:
    query = sa.select(EvalSet).where(EvalSet.org_id == user.org_id)
    if preset_id:
        query = query.where(EvalSet.preset_id == preset_id)
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=EvalSet.created_at,
        id_col=EvalSet.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={"org": user.org_id, "preset": preset_id},
    )
    return Page[SetOut](
        items=[await _set_out(session, r[0]) for r in rows], next_cursor=next_cursor
    )


@router.get("/sets/{set_id}", response_model=SetOut)
async def get_set(set_id: str, session: SessionDep, user: AdminDep) -> SetOut:
    try:
        return await _set_out(session, await ev.get_set(session, user.org_id, set_id))
    except ev.EvalError as exc:
        raise _http(exc) from None


@router.delete("/sets/{set_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_set(set_id: str, session: SessionDep, user: AdminDep, ip: ClientIpDep) -> Response:
    try:
        row = await ev.get_set(session, user.org_id, set_id)
    except ev.EvalError as exc:
        raise _http(exc) from None
    await session.delete(row)
    await audit.record(
        session,
        action="eval_set.deleted",
        target_type="eval_set",
        target_id=set_id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
    )
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/sets/{set_id}/items", response_model=list[ItemOut], status_code=201)
async def add_items(
    set_id: str, body: ItemsIn, session: SessionDep, user: AdminDep
) -> list[ItemOut]:
    try:
        row = await ev.get_set(session, user.org_id, set_id)
        items = await ev.add_items(
            session, user.org_id, row, [(i.description, i.expected) for i in body.items]
        )
    except ev.EvalError as exc:
        await session.rollback()
        raise _http(exc) from None
    await session.commit()
    return [
        ItemOut(id=i.id, description=i.description, expected=i.expected, created_at=i.created_at)
        for i in items
    ]


@router.get("/sets/{set_id}/items", response_model=Page[ItemOut])
async def list_items(
    set_id: str,
    session: SessionDep,
    user: AdminDep,
    limit: Annotated[int | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[ItemOut]:
    try:
        await ev.get_set(session, user.org_id, set_id)
    except ev.EvalError as exc:
        raise _http(exc) from None
    query = sa.select(EvalItem).where(EvalItem.org_id == user.org_id, EvalItem.set_id == set_id)
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=EvalItem.created_at,
        id_col=EvalItem.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={"org": user.org_id, "set": set_id},
    )
    return Page[ItemOut](
        items=[
            ItemOut(
                id=r[0].id,
                description=r[0].description,
                expected=r[0].expected,
                created_at=r[0].created_at,
            )
            for r in rows
        ],
        next_cursor=next_cursor,
    )


@router.delete("/sets/{set_id}/items/{item_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_item(set_id: str, item_id: str, session: SessionDep, user: AdminDep) -> Response:
    row = (
        await session.execute(
            sa.select(EvalItem).where(
                EvalItem.id == item_id, EvalItem.set_id == set_id, EvalItem.org_id == user.org_id
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Item not found")
    await session.delete(row)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def enforce_run_limits(request: Request, session: SessionDep, org_id: str) -> None:
    await ai_controls.ensure_allowed(session, org_id)
    decision = await request.app.state.rate_limiter.check(
        f"eval-run:{org_id}", ev.RUNS_PER_HOUR, 3600.0, fail_closed=True
    )
    if not decision.allowed:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Too many evaluation runs. Try again later.",
            headers={"Retry-After": str(decision.retry_after or 60)},
        )
    quotas = getattr(request.app.state, "quotas", None)
    if quotas is not None:
        await quotas.enforce(session, org_id, EVAL_RUNS, add=1)


async def meter_run(request: Request, org_id: str) -> None:
    accounting = getattr(request.app.state, "accounting", None)
    if accounting is not None:
        await accounting.meter.incr(org_id, EVAL_RUNS, 1)


@router.post("/sets/{set_id}/runs", response_model=RunOut, status_code=status.HTTP_201_CREATED)
async def run_set(
    set_id: str, body: RunIn, request: Request, session: SessionDep, user: AdminDep
) -> RunOut:
    await enforce_run_limits(request, session, user.org_id)
    try:
        row = await ev.get_set(session, user.org_id, set_id)
        run = await ev.run_set(
            session,
            user.org_id,
            user.id,
            row,
            prompt=body.prompt,
            threshold=body.threshold,
            judge=ev.get_judge(),
        )
    except ev.EvalError as exc:
        await session.rollback()
        raise _http(exc) from None
    await session.commit()
    await meter_run(request, user.org_id)
    return _run_out(run)


@router.get("/runs", response_model=Page[RunOut])
async def list_runs(
    session: SessionDep,
    user: AdminDep,
    set_id: Annotated[str | None, Query(alias="setId")] = None,
    detector_id: Annotated[str | None, Query(alias="detectorId")] = None,
    limit: Annotated[int | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[RunOut]:
    query = sa.select(EvalRun).where(EvalRun.org_id == user.org_id)
    if set_id:
        query = query.where(EvalRun.set_id == set_id)
    if detector_id:
        query = query.where(EvalRun.detector_id == detector_id)
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=EvalRun.created_at,
        id_col=EvalRun.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={"org": user.org_id, "set": set_id, "detector": detector_id},
    )
    return Page[RunOut](items=[_run_out(r[0]) for r in rows], next_cursor=next_cursor)


@router.get("/runs/{run_id}", response_model=RunOut)
async def get_run(run_id: str, session: SessionDep, user: AdminDep) -> RunOut:
    try:
        return _run_out(await ev.get_run(session, user.org_id, run_id))
    except ev.EvalError as exc:
        raise _http(exc) from None
