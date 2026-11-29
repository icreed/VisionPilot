"""Usage and limits for the caller's organisation. Behind ``feature.metering`` (404 while off).

Limits and warning states appear only while ``feature.quotas`` is also on for the org.
"""

from __future__ import annotations

from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession
from visionpilot_core.schema import CamelModel

from ..deps import CurrentUserDep, SessionDep, require_flag, require_member
from ..models import UsageMeter
from ..pagination import Page, paginate
from ..services import metering
from ..services.metering import METRICS, period_of
from ..services.quotas import FLAG as QUOTA_FLAG
from ..services.quotas import QuotaService, effective_plan_key

router = APIRouter(
    prefix="/usage",
    tags=["usage"],
    dependencies=[Depends(require_member), Depends(require_flag(metering.FLAG))],
)


class MetricOut(CamelModel):
    metric: str
    used: int
    limit: int | None
    #: ok | warn | blocked. Always ``ok`` while quotas are off.
    state: str
    #: plan | override | none
    limit_source: str
    dimensions: dict[str, int]


class SummaryOut(CamelModel):
    period: str
    plan: str
    quotas_enabled: bool
    metrics: list[MetricOut]


class HistoryOut(CamelModel):
    period: str
    metric: str
    value: int


async def build_summary(
    session: AsyncSession, quotas: QuotaService, org_id: str, period: str | None = None
) -> SummaryOut:
    """One org's usage for ``period`` (default: this month) with limits when quotas are on."""
    period = period or period_of()
    quotas_on = await quotas.gate.enabled(session, org_id, QUOTA_FLAG)
    totals = await metering.usage_totals(session, org_id, period)
    rows = (
        await session.execute(
            sa.select(UsageMeter.metric, UsageMeter.dimension, UsageMeter.value).where(
                UsageMeter.period == period,
                UsageMeter.org_id == org_id,
                UsageMeter.dimension != "",
            )
        )
    ).all()
    dims: dict[str, dict[str, int]] = {}
    for metric, dimension, value in rows:
        dims.setdefault(metric, {})[dimension] = int(value)

    out: list[MetricOut] = []
    for metric in METRICS:
        if quotas_on:
            decision = await quotas.evaluate(session, org_id, metric, add=0)
            out.append(
                MetricOut(
                    metric=metric,
                    used=decision.used,
                    limit=decision.limit,
                    state=decision.state,
                    limit_source=decision.source,
                    dimensions=dims.get(metric, {}),
                )
            )
        else:
            used = (
                await metering.live_cameras(session, org_id)
                if metric == metering.CAMERAS
                else totals.get(metric, 0)
            )
            out.append(
                MetricOut(
                    metric=metric,
                    used=used,
                    limit=None,
                    state="ok",
                    limit_source="none",
                    dimensions=dims.get(metric, {}),
                )
            )
    return SummaryOut(
        period=period,
        plan=await effective_plan_key(session, org_id),
        quotas_enabled=quotas_on,
        metrics=out,
    )


@router.get("/summary", response_model=SummaryOut)
async def summary(
    request: Request,
    session: SessionDep,
    user: CurrentUserDep,
    period: Annotated[str | None, Query(pattern=r"^\d{6}$")] = None,
) -> SummaryOut:
    return await build_summary(session, request.app.state.quotas, user.org_id, period)


@router.get("/history", response_model=Page[HistoryOut])
async def history(
    session: SessionDep,
    user: CurrentUserDep,
    metric: Annotated[str | None, Query(max_length=24)] = None,
    limit: Annotated[int | None, Query(ge=1, le=200)] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[HistoryOut]:
    """Past periods, newest first. Cursor pagination over ``(period, metric)``."""
    query = (
        sa.select(UsageMeter.period, UsageMeter.metric, sa.func.sum(UsageMeter.value))
        .where(UsageMeter.org_id == user.org_id)
        .group_by(UsageMeter.period, UsageMeter.metric)
    )
    if metric:
        query = query.where(UsageMeter.metric == metric)
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=UsageMeter.period,
        id_col=UsageMeter.metric,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0], r[1]),
        filters={"m": metric},
    )
    return Page[HistoryOut](
        items=[HistoryOut(period=p, metric=m, value=int(v or 0)) for p, m, v in rows],
        next_cursor=next_cursor,
    )
