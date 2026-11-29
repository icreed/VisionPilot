"""Per-org AI controls set by platform staff: a disable switch and a monthly spend cap (X-15).

Spend is model cost rows (``model_costs``) plus stored embeddings times
``EMBEDDING_COST_MICROS``, both for the current UTC month. Every AI entry point calls
``ensure_allowed`` so a disabled or capped org gets a 403 and no provider is called.
"""

from __future__ import annotations

from datetime import UTC, datetime

import sqlalchemy as sa
from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from ..models import EventEmbedding, ModelCost, Organization


def month_start(now: datetime | None = None) -> datetime:
    n = now or datetime.now(UTC)
    return datetime(n.year, n.month, 1, tzinfo=UTC)


async def spend_micros(
    session: AsyncSession, org_ids: list[str], *, now: datetime | None = None
) -> dict[str, dict[str, int]]:
    """``{org_id: {"model": micros, "embedding": micros, "embeddings": count}}`` this month."""
    start = month_start(now)
    out = {o: {"model": 0, "embedding": 0, "embeddings": 0} for o in org_ids}
    if not org_ids:
        return out
    rows = await session.execute(
        sa.select(ModelCost.org_id, sa.func.coalesce(sa.func.sum(ModelCost.cost_micros), 0))
        .where(ModelCost.org_id.in_(org_ids), ModelCost.created_at >= start)
        .group_by(ModelCost.org_id)
    )
    for org_id, total in rows:
        out[org_id]["model"] = int(total)
    rows = await session.execute(
        sa.select(EventEmbedding.org_id, sa.func.count(EventEmbedding.id))
        .where(EventEmbedding.org_id.in_(org_ids), EventEmbedding.created_at >= start)
        .group_by(EventEmbedding.org_id)
    )
    unit = get_settings().EMBEDDING_COST_MICROS
    for org_id, count in rows:
        out[org_id]["embeddings"] = int(count)
        out[org_id]["embedding"] = int(count) * unit
    return out


async def blocked_reason(session: AsyncSession, org_id: str) -> str | None:
    """``"disabled"``, ``"spend_cap"`` or ``None`` when AI features may run."""
    row = (
        await session.execute(
            sa.select(Organization.ai_disabled, Organization.ai_spend_cap_micros).where(
                Organization.id == org_id
            )
        )
    ).one_or_none()
    if row is None:
        return None
    disabled, cap = row
    if disabled:
        return "disabled"
    if cap is not None:
        spend = (await spend_micros(session, [org_id]))[org_id]
        if spend["model"] + spend["embedding"] >= cap:
            return "spend_cap"
    return None


async def ensure_allowed(session: AsyncSession, org_id: str) -> None:
    reason = await blocked_reason(session, org_id)
    if reason is not None:
        detail = (
            "AI features are disabled for this organization"
            if reason == "disabled"
            else "The monthly AI spend cap for this organization is reached"
        )
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail)
