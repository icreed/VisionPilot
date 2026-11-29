"""Feature flag checks outside a request, where only an org id is known."""

from __future__ import annotations

import time

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Organization
from .flags import EvalContext

PLAN_TTL_SECONDS = 60.0


class OrgFlagGate:
    """``enabled(session, org_id, key)`` for consumers, sweeps and services.

    The flag snapshot is already cached by ``FlagService``. This adds a short cache of each
    org's plan id, the one extra input a plan-scoped rule needs, so a busy org does not cost a
    query per frame.
    """

    def __init__(self, flags) -> None:  # noqa: ANN001
        self.flags = flags
        self._plans: dict[str, tuple[float, str | None]] = {}

    async def enabled(self, session: AsyncSession, org_id: str, key: str) -> bool:
        now = time.monotonic()
        cached = self._plans.get(org_id)
        if cached is None or now - cached[0] > PLAN_TTL_SECONDS:
            plan = (
                await session.execute(sa.select(Organization.plan).where(Organization.id == org_id))
            ).scalar_one_or_none()
            if len(self._plans) > 50_000:
                self._plans.clear()
            self._plans[org_id] = cached = (now, plan)
        return await self.flags.is_enabled(session, key, EvalContext(org_id=org_id, plan=cached[1]))

    def forget(self, org_id: str) -> None:
        self._plans.pop(org_id, None)
