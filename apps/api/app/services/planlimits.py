"""Plan-dependent settings that are not usage metrics: public API rate and retention bounds.

A plan row may carry these keys in ``limits`` (set from the admin console). When absent, the
defaults below apply by plan key, and an unknown plan key falls back to the ``free`` row.
"""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from ..models import Plan
from .quotas import effective_plan_key

PUBLIC_API_RPM = "public_api_rpm"
MEDIA_RETENTION_MAX_DAYS = "media_retention_max_days"
EVENT_RETENTION_MAX_DAYS = "event_retention_max_days"

WEBHOOK_ROWS_PER_SWEEP = "webhook_rows_per_sweep"

#: Keys accepted in a plan's ``limits`` besides the usage metrics.
SETTING_KEYS = (
    PUBLIC_API_RPM,
    MEDIA_RETENTION_MAX_DAYS,
    EVENT_RETENTION_MAX_DAYS,
    WEBHOOK_ROWS_PER_SWEEP,
)

#: Upper bound for deliveries one endpoint may take in a sweep, whatever a plan row says.
WEBHOOK_ROWS_HARD_MAX = 50

#: Lowest retention a tenant may set. One day keeps the reaper and the UI well defined.
MIN_RETENTION_DAYS = 1

_DEFAULTS: dict[str, dict[str, int]] = {
    "free": {PUBLIC_API_RPM: 60, MEDIA_RETENTION_MAX_DAYS: 7, EVENT_RETENTION_MAX_DAYS: 30},
    "pro": {PUBLIC_API_RPM: 600, MEDIA_RETENTION_MAX_DAYS: 30, EVENT_RETENTION_MAX_DAYS: 365},
    "business": {
        PUBLIC_API_RPM: 3000,
        MEDIA_RETENTION_MAX_DAYS: 90,
        EVENT_RETENTION_MAX_DAYS: 730,
    },
}


async def plan_setting(session: AsyncSession, org_id: str, key: str) -> int:
    plan_key = await effective_plan_key(session, org_id)
    limits: dict[str, Any] = (
        await session.execute(sa.select(Plan.limits).where(Plan.key == plan_key))
    ).scalar_one_or_none() or {}
    value = limits.get(key)
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return _DEFAULTS.get(plan_key, _DEFAULTS["free"])[key]


def clamp_webhook_rows(value: int) -> int:
    return max(1, min(int(value), WEBHOOK_ROWS_HARD_MAX))


async def webhook_rows_per_sweep(session: AsyncSession, org_id: str) -> int:
    """Deliveries one endpoint of this org may take per sweep.

    Plan ``limits["webhook_rows_per_sweep"]`` when set, else ``WEBHOOK_ROWS_PER_ENDPOINT``
    (default 5), always within 1..``WEBHOOK_ROWS_HARD_MAX``.
    """
    plan_key = await effective_plan_key(session, org_id)
    limits: dict[str, Any] = (
        await session.execute(sa.select(Plan.limits).where(Plan.key == plan_key))
    ).scalar_one_or_none() or {}
    value = limits.get(WEBHOOK_ROWS_PER_SWEEP)
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return clamp_webhook_rows(value)
    return clamp_webhook_rows(get_settings().WEBHOOK_ROWS_PER_ENDPOINT)
