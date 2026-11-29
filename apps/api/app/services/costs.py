"""Per-tenant model cost: records written from inference results, and the margin report.

Costs are integers in millionths of a US dollar so sums never accumulate float error. They come
from the ``cost_micros_per_call`` param on the model binding that served the call, set by a
platform admin; a binding without it reports zero.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from visionpilot_core import ModelUsage

from ..models import ModelCost, Organization, Plan

FLAG = "feature.cost_tracking"
MICROS_PER_CENT = 10_000


async def record_usage(
    session: AsyncSession,
    org_id: str,
    source_id: str | None,
    trigger_id: str | None,
    usage: list[ModelUsage],
) -> int:
    """Add one ``ModelCost`` row per usage entry. The caller commits."""
    for entry in usage:
        session.add(
            ModelCost(
                org_id=org_id,
                source_id=source_id,
                trigger_id=trigger_id,
                kind=entry.kind,
                binding_id=entry.binding_id,
                calls=entry.calls,
                cost_micros=entry.cost_micros,
            )
        )
    if usage:
        await session.flush()
    return len(usage)


PRUNE_BATCH = 5000
PRUNE_TIME_BUDGET_SECONDS = 300.0


async def prune_costs(
    *, now: datetime | None = None, time_budget_s: float = PRUNE_TIME_BUDGET_SECONDS
) -> int:
    """Delete cost rows past ``COST_RETENTION_DAYS`` in batches. Returns rows removed.

    Runs until nothing is left or ``time_budget_s`` is spent, so the rate is bounded by the
    database and not by an iteration cap. A run that hits the budget continues on the next one.
    """
    from ..config import get_settings
    from ..db import session_scope

    cutoff = (now or datetime.now(UTC)) - timedelta(days=get_settings().COST_RETENTION_DAYS)
    removed = 0
    deadline = time.monotonic() + time_budget_s
    while time.monotonic() < deadline:
        async with session_scope() as session:
            ids = list(
                (
                    await session.execute(
                        sa.select(ModelCost.id)
                        .where(ModelCost.created_at < cutoff)
                        .limit(PRUNE_BATCH)
                    )
                )
                .scalars()
                .all()
            )
            if not ids:
                break
            await session.execute(sa.delete(ModelCost).where(ModelCost.id.in_(ids)))
            removed += len(ids)
    return removed


def period_bounds(period: str) -> tuple[datetime, datetime]:
    """``YYYYMM`` to ``[start, end)`` in UTC. Raises ``ValueError`` on a malformed period."""
    if len(period) != 6 or not period.isdigit():
        raise ValueError("period must be YYYYMM")
    year, month = int(period[:4]), int(period[4:])
    if not 1 <= month <= 12:
        raise ValueError("period must be YYYYMM")
    start = datetime(year, month, 1, tzinfo=UTC)
    end = datetime(year + month // 12, month % 12 + 1, 1, tzinfo=UTC)
    return start, end


def margin_query(period: str, *, only_with_cost: bool = True) -> sa.Select:
    """Per-org revenue (the plan's monthly price) against model cost for ``period``."""
    start, end = period_bounds(period)
    window = [
        ModelCost.org_id == Organization.id,
        ModelCost.created_at >= start,
        ModelCost.created_at < end,
    ]
    cost = (
        sa.select(sa.func.coalesce(sa.func.sum(ModelCost.cost_micros), 0))
        .where(*window)
        .correlate(Organization)
        .scalar_subquery()
    )
    query = sa.select(
        Organization.id,
        Organization.name,
        Organization.created_at,
        Organization.plan,
        sa.func.coalesce(Plan.price_cents, 0).label("price_cents"),
        cost.label("cost_micros"),
    ).outerjoin(Plan, Plan.key == Organization.plan)
    if only_with_cost:
        query = query.where(sa.exists().where(*window).correlate(Organization))
    return query
