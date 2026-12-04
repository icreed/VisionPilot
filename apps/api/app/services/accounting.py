"""Glue between the event pipeline and metering, quotas and cost tracking.

One object, ``app.state.accounting``, so the consumer, orchestrator and sweeps share one buffer.
Every method is a no-op while its flag is off for the org, so shipping dark costs nothing.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from visionpilot_core import InferenceResult

from . import costs, metering
from .metering import ACTIONS, FEWSHOT_TOKENS, FRAMES, VLM_CALLS, Meter
from .orgflags import OrgFlagGate
from .quotas import QuotaService

log = logging.getLogger(__name__)


class Accounting:
    def __init__(self, flags, meter: Meter | None = None) -> None:  # noqa: ANN001
        self.gate = OrgFlagGate(flags)
        self.meter = meter or Meter()
        self.quotas = QuotaService(self.gate, self.meter)

    async def record_inference(self, session: AsyncSession, result: InferenceResult) -> None:
        """Meter one published inference result and record what its model calls cost."""
        org_id = result.org_id
        if await self.gate.enabled(session, org_id, metering.FLAG):
            await self.meter.incr(org_id, FRAMES, 1)
            vlm_calls = sum(u.calls for u in result.model_usage or [] if u.kind == "vlm")
            if vlm_calls:
                await self.meter.incr(org_id, VLM_CALLS, vlm_calls)
            fewshot_tokens = sum(u.tokens for u in result.model_usage or [] if u.kind == "fewshot")
            if fewshot_tokens:
                await self.meter.incr(org_id, FEWSHOT_TOKENS, fewshot_tokens)
        if result.model_usage and await self.gate.enabled(session, org_id, costs.FLAG):
            await costs.record_usage(
                session, org_id, result.source_id, result.trigger_id, result.model_usage
            )

    async def record_actions(
        self, session: AsyncSession, org_id: str, by_channel: dict[str, int]
    ) -> None:
        if not by_channel or not await self.gate.enabled(session, org_id, metering.FLAG):
            return
        for channel, count in by_channel.items():
            await self.meter.incr(org_id, ACTIONS, count, dimension=channel)

    async def flush(self, session: AsyncSession, redis: Any | None = None) -> int:
        """Write buffered counters, then refresh the Redis block keys for the orgs touched."""
        drained = await self.meter.flush(session)
        if redis is not None and drained:
            vlm_orgs = {o for (_p, o, m, _d) in drained if m == VLM_CALLS}
            if vlm_orgs:
                await self.quotas.sync_block_keys(session, redis, vlm_orgs)
        return len(drained)
