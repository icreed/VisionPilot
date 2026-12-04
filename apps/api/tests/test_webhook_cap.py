"""Per-endpoint webhook cap per sweep: default 5, plan override, hard maximum."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from test_public_api_compliance import Recorder, flags_on, new_endpoint  # noqa: F401

from app.config import get_settings
from app.models import Plan
from app.services import planlimits, webhooks
from app.services.quotas import ensure_default_plans


async def _queue(session_factory, org_id: str, n: int) -> None:  # noqa: ANN001
    async with session_factory() as session:
        for i in range(n):
            await webhooks.enqueue(session, org_id, "event.created", {"i": i})
        await session.commit()


async def _set_plan_cap(session_factory, value: object) -> None:  # noqa: ANN001
    async with session_factory() as session:
        await ensure_default_plans(session)
        plan = (await session.execute(sa.select(Plan).where(Plan.key == "free"))).scalar_one()
        plan.limits = {**plan.limits, planlimits.WEBHOOK_ROWS_PER_SWEEP: value}
        await session.commit()


@pytest.mark.usefixtures("flags_on")
class TestWebhookCap:
    async def test_default_is_five_per_endpoint(
        self,
        client,
        seeded,
        auth,
        session_factory,
        monkeypatch,  # noqa: ANN001
    ) -> None:
        headers = await auth(seeded["owner_email"])
        await new_endpoint(client, headers, monkeypatch=monkeypatch)
        await _queue(session_factory, seeded["org_id"], 12)
        assert await webhooks.deliver_due(Recorder()) == 5

    async def test_plan_override_raises_cap(
        self,
        client,
        seeded,
        auth,
        session_factory,
        monkeypatch,  # noqa: ANN001
    ) -> None:
        await _set_plan_cap(session_factory, 8)
        headers = await auth(seeded["owner_email"])
        await new_endpoint(client, headers, monkeypatch=monkeypatch)
        await _queue(session_factory, seeded["org_id"], 12)
        assert await webhooks.deliver_due(Recorder()) == 8

    async def test_hard_maximum_bounds_plan_value(
        self,
        client,
        seeded,
        session_factory,  # noqa: ANN001
    ) -> None:
        await _set_plan_cap(session_factory, 10_000)
        async with session_factory() as session:
            assert (
                await planlimits.webhook_rows_per_sweep(session, seeded["org_id"])
                == planlimits.WEBHOOK_ROWS_HARD_MAX
            )
        assert planlimits.clamp_webhook_rows(0) == 1

    async def test_invalid_plan_value_falls_back_to_setting(
        self,
        client,
        seeded,
        session_factory,
        monkeypatch,  # noqa: ANN001
    ) -> None:
        await _set_plan_cap(session_factory, "lots")
        monkeypatch.setenv("WEBHOOK_ROWS_PER_ENDPOINT", "3")
        get_settings.cache_clear()
        try:
            async with session_factory() as session:
                assert await planlimits.webhook_rows_per_sweep(session, seeded["org_id"]) == 3
        finally:
            monkeypatch.undo()
            get_settings.cache_clear()

    def test_setting_is_bounded(self, monkeypatch) -> None:  # noqa: ANN001
        monkeypatch.setenv("WEBHOOK_ROWS_PER_ENDPOINT", "500")
        get_settings.cache_clear()
        try:
            with pytest.raises(Exception):  # noqa: B017, PT011
                get_settings()
        finally:
            monkeypatch.undo()
            get_settings.cache_clear()
