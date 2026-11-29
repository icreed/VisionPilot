"""Fixes from the phase 5 review: config guard, billing redelivery, SSRF hops, cost pruning."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa

from app.config import Settings
from app.models import BillingEvent, ModelCost, OrgPlanState
from app.services import costs
from app.services.billing.base import WebhookEvent
from app.services.billing.service import apply_webhook


def test_fake_billing_refused_in_production(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.config import get_settings

    base = get_settings().model_dump()
    base.update(ENVIRONMENT="production", BILLING_PROVIDER="fake")
    with pytest.raises(ValueError, match="BILLING_PROVIDER"):
        Settings.model_validate(base)


async def test_ignored_event_applies_on_redelivery(session_factory, seeded) -> None:  # noqa: ANN001
    event = WebhookEvent(
        id="evt_early",
        type="customer.subscription.updated",
        kind="subscription.active",
        created=datetime.now(UTC),
        customer_id="cus_late",
        plan_key="pro",
    )
    async with session_factory() as session:
        assert await apply_webhook(session, "stripe", event, b"{}") == "ignored"
    async with session_factory() as session:
        session.add(OrgPlanState(org_id=seeded["org_id"], plan_key="free", customer_id="cus_late"))
        await session.commit()
    async with session_factory() as session:
        await apply_webhook(session, "stripe", event, b"{}")
    async with session_factory() as session:
        again = await apply_webhook(session, "stripe", event, b"{}")
        outcome = (
            await session.execute(
                sa.select(BillingEvent.outcome).where(BillingEvent.event_id == "evt_early")
            )
        ).scalar_one()
    assert again == "duplicate"
    assert outcome == "applied"


async def test_cost_rows_past_retention_are_pruned(session_factory, seeded) -> None:  # noqa: ANN001
    old = datetime.now(UTC) - timedelta(days=500)
    async with session_factory() as session:
        for created in (old, datetime.now(UTC)):
            session.add(
                ModelCost(
                    org_id=seeded["org_id"],
                    kind="vlm",
                    binding_id="b",
                    calls=1,
                    cost_micros=5,
                    created_at=created,
                )
            )
        await session.commit()
    assert await costs.prune_costs() == 1
    async with session_factory() as session:
        left = (await session.execute(sa.select(sa.func.count()).select_from(ModelCost))).scalar()
    assert left == 1
