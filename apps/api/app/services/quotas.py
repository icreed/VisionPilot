"""Plan limits: soft warning, hard block, admin override.

Effective limit for ``(org, metric)``, first match wins:

1. an unexpired ``QuotaOverride`` (a null ``limit_value`` means unlimited),
2. the org's plan ``limits[metric]``,
3. unlimited.

State is ``ok`` below ``soft_threshold_pct`` of the limit, ``warn`` from there up to the limit,
and ``blocked`` once ``used + requested`` would exceed it. Everything here is behind
``feature.quotas``: with the flag off nothing is warned or blocked.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession
from visionpilot_core import RedisKeys

from ..models import Organization, OrgPlanState, Plan, QuotaOverride
from . import audit
from .metering import (
    ACTIONS,
    ALARM_FORWARDS,
    CAMERAS,
    EMBEDDINGS,
    EVAL_RUNS,
    FRAMES,
    GAUGES,
    INCIDENT_SUMMARIES,
    METRICS,
    NL_DRAFTS,
    SEARCH_QUERIES,
    STORAGE_BYTES,
    VLM_CALLS,
    Meter,
    live_cameras,
    period_of,
    usage_totals,
)
from .orgflags import OrgFlagGate

log = logging.getLogger(__name__)

FLAG = "feature.quotas"
ERROR_CODE = "quota_exceeded"
BLOCK_KEY_TTL_SECONDS = 600

#: Seed plans. Inserted once by ``ensure_default_plans`` and edited in the admin console after.
DEFAULT_PLANS: tuple[dict[str, Any], ...] = (
    {
        "key": "free",
        "name": "Free",
        "price_cents": 0,
        "limits": {
            CAMERAS: 2,
            FRAMES: 20_000,
            VLM_CALLS: 200,
            ACTIONS: 200,
            STORAGE_BYTES: 1_000_000_000,
            NL_DRAFTS: 20,
            EMBEDDINGS: 2_000,
            SEARCH_QUERIES: 200,
            EVAL_RUNS: 20,
            INCIDENT_SUMMARIES: 20,
            ALARM_FORWARDS: 20,
        },
    },
    {
        "key": "pro",
        "name": "Pro",
        "price_cents": 4900,
        "limits": {
            CAMERAS: 10,
            FRAMES: 500_000,
            VLM_CALLS: 5_000,
            ACTIONS: 5_000,
            STORAGE_BYTES: 50_000_000_000,
            NL_DRAFTS: 200,
            EMBEDDINGS: 50_000,
            SEARCH_QUERIES: 5_000,
            EVAL_RUNS: 200,
            INCIDENT_SUMMARIES: 200,
            ALARM_FORWARDS: 200,
        },
    },
    {
        "key": "business",
        "name": "Business",
        "price_cents": 19900,
        "limits": {
            CAMERAS: 50,
            FRAMES: 3_000_000,
            VLM_CALLS: 50_000,
            ACTIONS: 50_000,
            STORAGE_BYTES: 500_000_000_000,
            NL_DRAFTS: 1_000,
            EMBEDDINGS: 500_000,
            SEARCH_QUERIES: 50_000,
            EVAL_RUNS: 2_000,
            INCIDENT_SUMMARIES: 2_000,
            ALARM_FORWARDS: 2_000,
        },
    },
)

LIVE_STATES = {"active", "trialing", "past_due"}


@dataclass(frozen=True, slots=True)
class Decision:
    metric: str
    used: int
    limit: int | None
    state: str  # ok | warn | blocked
    source: str  # plan | override | none
    plan_key: str

    def body(self) -> dict[str, Any]:
        return {
            "code": ERROR_CODE,
            "metric": self.metric,
            "used": self.used,
            "limit": self.limit,
            "plan": self.plan_key,
            "message": (
                f"Your {self.plan_key} plan limit for {self.metric.replace('_', ' ')} "
                f"({self.limit}) has been reached. Upgrade your plan or contact support."
            ),
        }


class QuotaExceeded(HTTPException):
    def __init__(self, decision: Decision) -> None:
        super().__init__(status_code=status.HTTP_403_FORBIDDEN, detail=decision.body())
        self.decision = decision


async def ensure_default_plans(session: AsyncSession) -> int:
    """Insert any seed plan that is missing. Never overwrites an edited plan."""
    existing = set((await session.execute(sa.select(Plan.key))).scalars().all())
    created = 0
    for spec in DEFAULT_PLANS:
        if spec["key"] in existing:
            continue
        session.add(Plan(**spec))
        created += 1
    if created:
        await session.flush()
    return created


async def effective_plan_key(session: AsyncSession, org_id: str) -> str:
    state = (await session.execute(select_state(org_id))).scalar_one_or_none()
    if state is not None:
        return state.plan_key if state.status in LIVE_STATES else "free"
    plan = (
        await session.execute(sa.select(Organization.plan).where(Organization.id == org_id))
    ).scalar_one_or_none()
    return plan or "free"


def select_state(org_id: str) -> sa.Select:
    return sa.select(OrgPlanState).where(OrgPlanState.org_id == org_id)


def _seed_limits(plan_key: str) -> dict[str, Any] | None:
    """Limits of a seed plan whose row has not been inserted yet."""
    for spec in DEFAULT_PLANS:
        if spec["key"] == plan_key:
            return dict(spec["limits"])
    return None


def classify(used: int, limit: int | None, soft_pct: int) -> str:
    if limit is None:
        return "ok"
    if used > limit:
        return "blocked"
    if limit > 0 and used * 100 >= limit * soft_pct:
        return "warn"
    return "ok"


async def resolve_limit(
    session: AsyncSession, org_id: str, metric: str, now: datetime | None = None
) -> tuple[int | None, str, str, int]:
    """``(limit, source, plan_key, soft_pct)`` for one metric."""
    moment = now or datetime.now(UTC)
    plan_key = await effective_plan_key(session, org_id)
    plan = (await session.execute(sa.select(Plan).where(Plan.key == plan_key))).scalar_one_or_none()
    soft = plan.soft_threshold_pct if plan else 80
    override = (
        await session.execute(
            sa.select(QuotaOverride).where(
                QuotaOverride.org_id == org_id, QuotaOverride.metric == metric
            )
        )
    ).scalar_one_or_none()
    if override is not None:
        expires = override.expires_at
        if expires is not None and expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        if expires is None or expires > moment:
            return override.limit_value, "override", plan_key, soft
    limits: dict[str, Any] | None = plan.limits if plan is not None else _seed_limits(plan_key)
    if limits is not None and metric in limits:
        raw = limits[metric]
        return (None if raw is None else int(raw)), "plan", plan_key, soft
    return None, "none", plan_key, soft


class QuotaService:
    """Checks limits against metered usage. One instance on ``app.state.quotas``."""

    def __init__(self, gate: OrgFlagGate, meter: Meter) -> None:
        self.gate = gate
        self.meter = meter
        #: (org, metric, period) already warned about, so a warning is audited once.
        self._warned: set[tuple[str, str, str]] = set()

    async def used(self, session: AsyncSession, org_id: str, metric: str, period: str) -> int:
        if metric == CAMERAS:
            return await live_cameras(session, org_id)
        totals = await usage_totals(session, org_id, period)
        value = totals.get(metric, 0)
        # Gauges are snapshots; counters also include what this process has not flushed yet.
        return value if metric in GAUGES else value + self.meter.pending(org_id, metric)

    async def evaluate(
        self, session: AsyncSession, org_id: str, metric: str, add: int = 1
    ) -> Decision:
        if metric not in METRICS:
            raise ValueError(f"unknown metric {metric!r}")
        period = period_of()
        limit, source, plan_key, soft = await resolve_limit(session, org_id, metric)
        used = await self.used(session, org_id, metric, period)
        state = classify(used + add, limit, soft)
        return Decision(metric, used, limit, state, source, plan_key)

    async def check(
        self, session: AsyncSession, org_id: str, metric: str, add: int = 1
    ) -> Decision | None:
        """Decision for ``add`` more units, or ``None`` when ``feature.quotas`` is off. Does not
        raise; callers that cannot raise (consumers) use this."""
        if not await self.gate.enabled(session, org_id, FLAG):
            return None
        decision = await self.evaluate(session, org_id, metric, add)
        if decision.state == "warn":
            await self._warn_once(session, org_id, decision)
        elif decision.state == "blocked":
            await audit.record(
                session,
                action="quota.blocked",
                target_type="organization",
                target_id=org_id,
                org_id=org_id,
                metadata={"metric": metric, "used": decision.used, "limit": decision.limit},
            )
        return decision

    async def enforce(
        self, session: AsyncSession, org_id: str, metric: str, add: int = 1
    ) -> Decision | None:
        """Like ``check`` but raises ``QuotaExceeded`` (HTTP 403, code ``quota_exceeded``)."""
        decision = await self.check(session, org_id, metric, add)
        if decision is not None and decision.state == "blocked":
            raise QuotaExceeded(decision)
        return decision

    async def _warn_once(self, session: AsyncSession, org_id: str, decision: Decision) -> None:
        key = (org_id, decision.metric, period_of())
        if key in self._warned:
            return
        if len(self._warned) > 100_000:
            self._warned.clear()
        self._warned.add(key)
        await audit.record(
            session,
            action="quota.soft_limit",
            target_type="organization",
            target_id=org_id,
            org_id=org_id,
            metadata={"metric": decision.metric, "used": decision.used, "limit": decision.limit},
        )

    async def sync_block_keys(self, session: AsyncSession, redis: Any, org_ids: set[str]) -> int:
        """Publish whether each org is over its hard ``vlm_calls`` limit, for the inference
        worker. Returns how many orgs are blocked. Quotas off for an org clears its key."""
        blocked = 0
        for org_id in org_ids:
            key = RedisKeys.quota_block(org_id, VLM_CALLS)
            over = False
            if await self.gate.enabled(session, org_id, FLAG):
                decision = await self.evaluate(session, org_id, VLM_CALLS, add=0)
                over = decision.limit is not None and decision.used >= decision.limit
            if over:
                await redis.set(key, "1", ex=BLOCK_KEY_TTL_SECONDS)
                blocked += 1
            else:
                await redis.delete(key)
        return blocked


__all__ = [
    "ACTIONS",
    "FRAMES",
    "Decision",
    "QuotaExceeded",
    "QuotaService",
    "classify",
    "ensure_default_plans",
    "resolve_limit",
]
