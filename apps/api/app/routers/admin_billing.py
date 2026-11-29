"""Platform admin views for plans, usage, quota overrides, billing events and model cost.

Every route requires platform admin (router level) and its own feature flag, so a feature that is
off answers 404 even to staff. Writes record an audit row with the old and new value and a
reason, which also surfaces them in the activity feed of the admin console.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Annotated, Any

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import Field, field_validator
from visionpilot_core import RedisKeys
from visionpilot_core.schema import CamelModel

from ..deps import ClientIpDep, PlatformAdminDep, SessionDep, require_flag, require_platform_admin
from ..models import BillingEvent, ModelCost, Organization, Plan, QuotaOverride
from ..pagination import Page, paginate
from ..schemas import OkResponse
from ..services import audit, costs
from ..services.metering import METRICS, VLM_CALLS
from ..services.planlimits import SETTING_KEYS
from ..services.quotas import ensure_default_plans
from .usage import SummaryOut, build_summary

router = APIRouter(
    prefix="/admin",
    tags=["admin-billing"],
    dependencies=[Depends(require_platform_admin)],
)

LimitQ = Annotated[int | None, Query(ge=1, le=200, description="Page size, default 50, max 200")]
CursorQ = Annotated[str | None, Query()]
PLAN_KEY = re.compile(r"^[a-z][a-z0-9_]{0,31}$")


def _check_limits(limits: dict[str, Any]) -> dict[str, Any]:
    for metric, value in limits.items():
        if metric not in METRICS and metric not in SETTING_KEYS:
            raise ValueError(f"unknown metric {metric!r}")
        if value is not None and (
            not isinstance(value, int) or isinstance(value, bool) or value < 0
        ):
            raise ValueError(f"limit for {metric} must be a non-negative integer or null")
    return limits


# ============================================================ plans


class PlanAdminOut(CamelModel):
    key: str
    name: str
    price_cents: int
    soft_threshold_pct: int
    limits: dict[str, Any]
    processor_price_id: str | None
    active: bool
    updated_at: datetime


class PlanWrite(CamelModel):
    name: Annotated[str, Field(min_length=1, max_length=80)]
    price_cents: Annotated[int, Field(ge=0, le=100_000_000)] = 0
    soft_threshold_pct: Annotated[int, Field(ge=1, le=100)] = 80
    limits: dict[str, Any] = Field(default_factory=dict)
    processor_price_id: Annotated[str | None, Field(max_length=120)] = None
    active: bool = True
    reason: Annotated[str, Field(min_length=1, max_length=500)]

    @field_validator("limits")
    @classmethod
    def _limits(cls, value: dict[str, Any]) -> dict[str, Any]:
        return _check_limits(value)


class PlanCreate(PlanWrite):
    key: Annotated[str, Field(min_length=1, max_length=32)]


def _plan_admin(plan: Plan) -> PlanAdminOut:
    return PlanAdminOut(
        key=plan.key,
        name=plan.name,
        price_cents=plan.price_cents,
        soft_threshold_pct=plan.soft_threshold_pct,
        limits=dict(plan.limits or {}),
        processor_price_id=plan.processor_price_id,
        active=plan.active,
        updated_at=plan.updated_at,
    )


def _plan_snapshot(plan: Plan) -> dict[str, Any]:
    return {
        "name": plan.name,
        "priceCents": plan.price_cents,
        "softThresholdPct": plan.soft_threshold_pct,
        "limits": dict(plan.limits or {}),
        "active": plan.active,
    }


@router.get(
    "/plans",
    response_model=Page[PlanAdminOut],
    dependencies=[Depends(require_flag("feature.quotas"))],
)
async def list_plans(session: SessionDep, limit: LimitQ = None, cursor: CursorQ = None):
    await ensure_default_plans(session)
    await session.commit()
    rows, next_cursor = await paginate(
        session,
        sa.select(Plan),
        sort_col=Plan.price_cents,
        id_col=Plan.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].price_cents, r[0].id),
        descending=False,
    )
    return Page[PlanAdminOut](items=[_plan_admin(p) for (p,) in rows], next_cursor=next_cursor)


@router.post(
    "/plans",
    response_model=PlanAdminOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_flag("feature.quotas"))],
)
async def create_plan(
    body: PlanCreate, session: SessionDep, user: PlatformAdminDep, ip: ClientIpDep
):
    if not PLAN_KEY.match(body.key):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Invalid plan key")
    await ensure_default_plans(session)
    if (await session.execute(sa.select(Plan.id).where(Plan.key == body.key))).first():
        raise HTTPException(status.HTTP_409_CONFLICT, "Plan key already exists")
    plan = Plan(
        key=body.key,
        name=body.name,
        price_cents=body.price_cents,
        soft_threshold_pct=body.soft_threshold_pct,
        limits=body.limits,
        processor_price_id=body.processor_price_id,
        active=body.active,
    )
    session.add(plan)
    await session.flush()
    await audit.record(
        session,
        action="plan.created",
        target_type="plan",
        target_id=plan.key,
        actor_id=user.id,
        ip=ip,
        metadata={"new": _plan_snapshot(plan), "reason": body.reason},
    )
    await session.commit()
    return _plan_admin(plan)


@router.put(
    "/plans/{key}",
    response_model=PlanAdminOut,
    dependencies=[Depends(require_flag("feature.quotas"))],
)
async def update_plan(
    key: str, body: PlanWrite, session: SessionDep, user: PlatformAdminDep, ip: ClientIpDep
):
    await ensure_default_plans(session)
    plan = (await session.execute(sa.select(Plan).where(Plan.key == key))).scalar_one_or_none()
    if plan is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Plan not found")
    old = _plan_snapshot(plan)
    plan.name = body.name
    plan.price_cents = body.price_cents
    plan.soft_threshold_pct = body.soft_threshold_pct
    plan.limits = body.limits
    plan.processor_price_id = body.processor_price_id
    plan.active = body.active
    await audit.record(
        session,
        action="plan.updated",
        target_type="plan",
        target_id=key,
        actor_id=user.id,
        ip=ip,
        metadata={"old": old, "new": _plan_snapshot(plan), "reason": body.reason},
    )
    await session.commit()
    return _plan_admin(plan)


# ============================================================ org usage


async def _require_org(session: SessionDep, org_id: str) -> Organization:
    org = (
        await session.execute(sa.select(Organization).where(Organization.id == org_id))
    ).scalar_one_or_none()
    if org is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Organization not found")
    return org


@router.get(
    "/orgs/{org_id}/usage",
    response_model=SummaryOut,
    dependencies=[Depends(require_flag("feature.metering"))],
)
async def org_usage(
    org_id: str,
    request: Request,
    session: SessionDep,
    period: Annotated[str | None, Query(pattern=r"^\d{6}$")] = None,
):
    await _require_org(session, org_id)
    return await build_summary(session, request.app.state.quotas, org_id, period)


# ============================================================ quota overrides


class OverrideOut(CamelModel):
    id: str
    org_id: str
    metric: str
    limit_value: int | None
    expires_at: datetime | None
    reason: str
    created_by_id: str | None
    created_at: datetime


class OverrideWrite(CamelModel):
    #: ``null`` removes the cap for this metric.
    limit_value: Annotated[int | None, Field(ge=0)] = None
    expires_at: datetime | None = None
    reason: Annotated[str, Field(min_length=1, max_length=300)]


def _override_out(o: QuotaOverride) -> OverrideOut:
    return OverrideOut(
        id=o.id,
        org_id=o.org_id,
        metric=o.metric,
        limit_value=o.limit_value,
        expires_at=o.expires_at,
        reason=o.reason,
        created_by_id=o.created_by_id,
        created_at=o.created_at,
    )


async def _clear_block(request: Request, session: SessionDep, org_id: str) -> None:
    """Best effort: re-evaluate the inference worker's block key after an override changes."""
    bus = getattr(request.app.state, "bus", None)
    quotas = getattr(request.app.state, "quotas", None)
    if bus is None or quotas is None:
        return
    try:
        await quotas.sync_block_keys(session, bus.client, {org_id})
    except Exception:  # noqa: BLE001
        # Redis being down must not fail the override. The key also expires on its own.
        pass


@router.get(
    "/orgs/{org_id}/quota-overrides",
    response_model=Page[OverrideOut],
    dependencies=[Depends(require_flag("feature.quotas"))],
)
async def list_overrides(
    org_id: str, session: SessionDep, limit: LimitQ = None, cursor: CursorQ = None
):
    await _require_org(session, org_id)
    rows, next_cursor = await paginate(
        session,
        sa.select(QuotaOverride).where(QuotaOverride.org_id == org_id),
        sort_col=QuotaOverride.created_at,
        id_col=QuotaOverride.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={"o": org_id},
    )
    return Page[OverrideOut](items=[_override_out(o) for (o,) in rows], next_cursor=next_cursor)


@router.put(
    "/orgs/{org_id}/quota-overrides/{metric}",
    response_model=OverrideOut,
    dependencies=[Depends(require_flag("feature.quotas"))],
)
async def set_override(
    org_id: str,
    metric: str,
    body: OverrideWrite,
    request: Request,
    session: SessionDep,
    user: PlatformAdminDep,
    ip: ClientIpDep,
):
    if metric not in METRICS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Unknown metric")
    if body.expires_at is not None:
        expires = body.expires_at if body.expires_at.tzinfo else body.expires_at.replace(tzinfo=UTC)
        if expires <= datetime.now(UTC):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "expiresAt is in the past")
    await _require_org(session, org_id)
    row = (
        await session.execute(
            sa.select(QuotaOverride).where(
                QuotaOverride.org_id == org_id, QuotaOverride.metric == metric
            )
        )
    ).scalar_one_or_none()
    old = None
    if row is None:
        row = QuotaOverride(org_id=org_id, metric=metric, reason=body.reason)
        session.add(row)
    else:
        old = {
            "limit": row.limit_value,
            "expiresAt": row.expires_at.isoformat() if row.expires_at else None,
        }
    row.limit_value = body.limit_value
    row.expires_at = body.expires_at
    row.reason = body.reason
    row.created_by_id = user.id
    await session.flush()
    await audit.record(
        session,
        action="quota.override_set",
        target_type="organization",
        target_id=org_id,
        org_id=org_id,
        actor_id=user.id,
        ip=ip,
        metadata={
            "metric": metric,
            "old": old,
            "new": {
                "limit": row.limit_value,
                "expiresAt": body.expires_at.isoformat() if body.expires_at else None,
            },
            "reason": body.reason,
        },
    )
    await session.commit()
    await _clear_block(request, session, org_id)
    return _override_out(row)


@router.delete(
    "/orgs/{org_id}/quota-overrides/{metric}",
    response_model=OkResponse,
    dependencies=[Depends(require_flag("feature.quotas"))],
)
async def delete_override(
    org_id: str,
    metric: str,
    request: Request,
    session: SessionDep,
    user: PlatformAdminDep,
    ip: ClientIpDep,
):
    row = (
        await session.execute(
            sa.select(QuotaOverride).where(
                QuotaOverride.org_id == org_id, QuotaOverride.metric == metric
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Override not found")
    await session.delete(row)
    await audit.record(
        session,
        action="quota.override_removed",
        target_type="organization",
        target_id=org_id,
        org_id=org_id,
        actor_id=user.id,
        ip=ip,
        metadata={"metric": metric, "old": {"limit": row.limit_value}},
    )
    await session.commit()
    await _clear_block(request, session, org_id)
    return OkResponse()


# ============================================================ billing events


class BillingEventOut(CamelModel):
    id: str
    provider: str
    event_id: str
    type: str
    org_id: str | None
    outcome: str
    received_at: datetime


@router.get(
    "/billing/events",
    response_model=Page[BillingEventOut],
    dependencies=[Depends(require_flag("feature.billing"))],
)
async def list_billing_events(
    session: SessionDep,
    org_id: Annotated[str | None, Query(alias="orgId", max_length=32)] = None,
    limit: LimitQ = None,
    cursor: CursorQ = None,
):
    query = sa.select(BillingEvent)
    if org_id:
        query = query.where(BillingEvent.org_id == org_id)
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=BillingEvent.received_at,
        id_col=BillingEvent.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].received_at, r[0].id),
        filters={"o": org_id},
    )
    return Page[BillingEventOut](
        items=[
            BillingEventOut(
                id=e.id,
                provider=e.provider,
                event_id=e.event_id,
                type=e.type,
                org_id=e.org_id,
                outcome=e.outcome,
                received_at=e.received_at,
            )
            for (e,) in rows
        ],
        next_cursor=next_cursor,
    )


# ============================================================ cost


class MarginOut(CamelModel):
    org_id: str
    org_name: str
    plan: str
    revenue_micros: int
    cost_micros: int
    margin_micros: int


class BreakdownOut(CamelModel):
    key: str
    kind: str
    calls: int
    cost_micros: int


def _period(period: str | None) -> str:
    value = period or datetime.now(UTC).strftime("%Y%m")
    try:
        costs.period_bounds(value)
    except ValueError:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "period must be YYYYMM") from None
    return value


@router.get(
    "/cost/margin",
    response_model=Page[MarginOut],
    dependencies=[Depends(require_flag("feature.cost_tracking"))],
)
async def margin_report(
    session: SessionDep,
    period: Annotated[str | None, Query(pattern=r"^\d{6}$")] = None,
    include_idle: Annotated[bool, Query(alias="includeIdle")] = False,
    limit: LimitQ = None,
    cursor: CursorQ = None,
):
    """Plan revenue against model cost per org for one month. Orgs with no model cost in the
    month are left out unless ``includeIdle`` is set."""
    value = _period(period)
    rows, next_cursor = await paginate(
        session,
        costs.margin_query(value, only_with_cost=not include_idle),
        sort_col=Organization.created_at,
        id_col=Organization.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r.created_at, r.id),
        filters={"p": value, "i": include_idle},
    )
    items = []
    for row in rows:
        revenue = int(row.price_cents) * costs.MICROS_PER_CENT
        cost = int(row.cost_micros or 0)
        items.append(
            MarginOut(
                org_id=row.id,
                org_name=row.name,
                plan=row.plan,
                revenue_micros=revenue,
                cost_micros=cost,
                margin_micros=revenue - cost,
            )
        )
    return Page[MarginOut](items=items, next_cursor=next_cursor)


@router.get(
    "/cost/breakdown",
    response_model=Page[BreakdownOut],
    dependencies=[Depends(require_flag("feature.cost_tracking"))],
)
async def cost_breakdown(
    session: SessionDep,
    org_id: Annotated[str, Query(alias="orgId", max_length=32)],
    group_by: Annotated[str, Query(alias="groupBy", pattern="^(camera|trigger)$")] = "camera",
    period: Annotated[str | None, Query(pattern=r"^\d{6}$")] = None,
    limit: LimitQ = None,
    cursor: CursorQ = None,
):
    """One org's model cost grouped by camera or by trigger, for one month."""
    value = _period(period)
    start, end = costs.period_bounds(value)
    column = ModelCost.source_id if group_by == "camera" else ModelCost.trigger_id
    key = sa.func.coalesce(column, "")
    query = (
        sa.select(
            key.label("k"),
            sa.func.sum(ModelCost.calls).label("calls"),
            sa.func.sum(ModelCost.cost_micros).label("cost"),
        )
        .where(
            ModelCost.org_id == org_id,
            ModelCost.created_at >= start,
            ModelCost.created_at < end,
        )
        .group_by(key)
    )
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=key,
        id_col=key,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r.k, r.k),
        filters={"o": org_id, "g": group_by, "p": value},
    )
    return Page[BreakdownOut](
        items=[
            BreakdownOut(
                key=r.k, kind=group_by, calls=int(r.calls or 0), cost_micros=int(r.cost or 0)
            )
            for r in rows
        ],
        next_cursor=next_cursor,
    )


__all__ = ["RedisKeys", "VLM_CALLS", "router"]
