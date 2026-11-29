"""Plans, metering, quotas, billing webhooks and model cost.

SQLite and fakes only. Webhooks are signed locally with the same HMAC scheme the processors use,
so signature checks run for real; no processor is contacted. The Postgres partitioned
``usage_meter`` DDL is not exercised here (see docs/VERIFICATION.md).
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from visionpilot_core import InferenceResult, ModelUsage, RedisKeys

from app.models import (
    Base,
    BillingEvent,
    CameraSource,
    ModelCost,
    Organization,
    OrgPlanState,
    Plan,
    UsageMeter,
)
from app.services import metering
from app.services.accounting import Accounting
from app.services.billing import StripeAdapter
from app.services.billing.base import SignatureError, sign
from app.services.billing.fake import FakeBillingProvider, signed_headers
from app.services.billing.stripe import parse_event
from app.services.flags import ensure_defaults
from app.services.metering import MemoryBuffer, Meter, RedisBuffer, period_of
from app.services.quotas import classify, ensure_default_plans

SECRET = "whsec_test_secret_value"
ALL_FLAGS = [
    "feature.metering",
    "feature.quotas",
    "feature.billing",
    "feature.cost_tracking",
]


async def set_flags(client: AsyncClient, session_factory, keys: list[str], on: bool = True) -> None:  # noqa: ANN001
    async with session_factory() as session:
        await ensure_defaults(session)
        for key in keys:
            await session.execute(
                sa.text("UPDATE feature_flags SET enabled = :v WHERE key = :k"),
                {"v": 1 if on else 0, "k": key},
            )
        await session.commit()
    client._app.state.flags.invalidate()  # type: ignore[attr-defined]


@pytest.fixture
async def flags_on(client, session_factory) -> None:  # noqa: ANN001
    await set_flags(client, session_factory, ALL_FLAGS)


@pytest.fixture
def provider(client) -> FakeBillingProvider:  # noqa: ANN001
    fake = FakeBillingProvider(SECRET)
    client._app.state.billing_provider = fake  # type: ignore[attr-defined]
    return fake


def event_body(event_id: str, **fields) -> bytes:  # noqa: ANN003
    base = {
        "id": event_id,
        "type": "subscription.updated",
        "kind": "subscription.active",
        "created": int(time.time()),
    }
    return json.dumps({**base, **fields}).encode()


async def post_webhook(client: AsyncClient, body: bytes, *, secret: str = SECRET, ts=None):  # noqa: ANN001
    headers = signed_headers(secret, body, ts if ts is not None else int(time.time()))
    return await client.post("/api/billing/webhooks/fake", content=body, headers=headers)


# ---------------------------------------------------------------- metering


class TestMetering:
    def test_period_and_partition_ddl(self) -> None:
        assert period_of(datetime(2026, 11, 30, 23, 59, tzinfo=UTC)) == "202611"
        statements = metering.partition_statements(2026, 11, 3)
        assert statements[0].endswith("FROM ('202611') TO ('202612')")
        assert statements[2].endswith("FROM ('202701') TO ('202702')")
        assert all("IF NOT EXISTS" in s for s in statements)

    def test_safe_partition_statements_move_default_rows_first(self) -> None:
        statements = metering.safe_partition_statements(2026, 12, 2)
        assert statements[0] == "LOCK TABLE usage_meter_default IN EXCLUSIVE MODE"
        assert len(statements) == 1 + 4 * 2
        copy, delete, create, restore = statements[1:5]
        assert copy.startswith("CREATE TEMP TABLE usage_meter_move_202612 ON COMMIT DROP AS")
        assert "period >= '202612' AND period < '202701'" in copy
        assert delete.startswith("DELETE FROM usage_meter_default WHERE period >= '202612'")
        assert create.endswith("FROM ('202612') TO ('202701')") and "IF NOT EXISTS" in create
        assert restore == "INSERT INTO usage_meter SELECT * FROM usage_meter_move_202612"
        # Order matters: copy, delete, create, restore, for each month in turn.
        assert "usage_meter_move_202701" in statements[5]

    async def test_batched_increments_aggregate_in_one_flush(self, session_factory) -> None:  # noqa: ANN001
        meter = Meter()
        for _ in range(250):
            await meter.incr("org_a", "frames")
        await meter.incr("org_a", "actions", 2, dimension="EMAIL")
        await meter.incr("org_a", "actions", 1, dimension="SMS")
        await meter.incr("org_b", "frames", 7)
        assert isinstance(meter.buffer, MemoryBuffer)
        assert len(meter.buffer) == 4, "250 increments are one counter, not 250 rows"
        async with session_factory() as session:
            await meter.flush(session)
            await meter.incr("org_a", "frames", 5)
            await meter.flush(session)
            totals = await metering.usage_totals(session, "org_a", period_of())
            assert totals == {"frames": 255, "actions": 3}
            assert await metering.usage_by_dimension(session, "org_a", period_of(), "actions") == {
                "EMAIL": 2,
                "SMS": 1,
            }
            assert (await metering.usage_totals(session, "org_b", period_of()))["frames"] == 7

    async def test_flush_failure_puts_counts_back(self, session_factory, monkeypatch) -> None:  # noqa: ANN001
        meter = Meter()
        await meter.incr("org_a", "frames", 3)

        async def boom(*_a, **_k):  # noqa: ANN002, ANN003
            raise RuntimeError("db down")

        monkeypatch.setattr(metering, "upsert_usage", boom)
        async with session_factory() as session:
            with pytest.raises(RuntimeError):
                await meter.flush(session)
        assert meter.pending("org_a", "frames") == 3

    async def test_gauges_cannot_be_incremented(self) -> None:
        with pytest.raises(ValueError):
            await Meter().incr("org_a", "cameras")

    async def test_gauge_snapshot_overwrites(self, seeded, session_factory) -> None:  # noqa: ANN001
        async with session_factory() as session:
            await metering.snapshot_gauges(session)
            await metering.snapshot_gauges(session)
            totals = await metering.usage_totals(session, seeded["org_id"], period_of())
        assert totals["cameras"] == 1, "second snapshot replaces the first, it does not add"

    async def test_redis_buffer_drains_atomically(self) -> None:
        class FakeRedis:
            def __init__(self) -> None:
                self.data: dict[str, dict[str, int]] = {}

            async def hincrby(self, key, field, amount):  # noqa: ANN001
                self.data.setdefault(key, {})
                self.data[key][field] = self.data[key].get(field, 0) + amount

            async def rename(self, src, dst):  # noqa: ANN001
                if src not in self.data:
                    raise RuntimeError("ERR no such key")
                self.data[dst] = self.data.pop(src)

            async def hgetall(self, key):  # noqa: ANN001
                return {k.encode(): str(v).encode() for k, v in self.data[key].items()}

            async def delete(self, key):  # noqa: ANN001
                self.data.pop(key, None)

        meter = Meter(RedisBuffer(FakeRedis()))
        assert await meter.buffer.drain() == {}
        await meter.incr("org_a", "frames", 2)
        await meter.incr("org_a", "frames", 3)
        drained = await meter.buffer.drain()
        assert drained == {(period_of(), "org_a", "frames", ""): 5}
        assert await meter.buffer.drain() == {}

    async def test_summary_endpoint_and_flag(
        self,
        client,
        seeded,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        headers = await auth(seeded["member_email"])
        assert (await client.get("/api/usage/summary", headers=headers)).status_code == 404
        await set_flags(client, session_factory, ["feature.metering"])
        meter = client._app.state.accounting.meter  # type: ignore[attr-defined]
        await meter.incr(seeded["org_id"], "frames", 4)
        async with session_factory() as session:
            await meter.flush(session)
        body = (await client.get("/api/usage/summary", headers=headers)).json()
        frames = next(m for m in body["metrics"] if m["metric"] == "frames")
        assert frames["used"] == 4 and frames["limit"] is None and body["quotasEnabled"] is False
        history = (await client.get("/api/usage/history", headers=headers)).json()
        assert {"period", "metric", "value"} <= set(history["items"][0])
        assert "nextCursor" in history

    async def test_other_org_usage_is_not_visible(
        self,
        client,
        seeded,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        await set_flags(client, session_factory, ["feature.metering"])
        meter = client._app.state.accounting.meter  # type: ignore[attr-defined]
        await meter.incr(seeded["other_org_id"], "frames", 99)
        async with session_factory() as session:
            await meter.flush(session)
        headers = await auth(seeded["member_email"])
        body = (await client.get("/api/usage/summary", headers=headers)).json()
        assert next(m for m in body["metrics"] if m["metric"] == "frames")["used"] == 0


# ---------------------------------------------------------------- quotas


async def add_camera(client: AsyncClient, headers, n: int):  # noqa: ANN001
    return await client.post(
        "/api/sources",
        json={"name": f"Cam {n}", "streamUrl": f"rtsp://10.0.0.{n}:554/s"},
        headers=headers,
    )


class TestQuotas:
    def test_classify(self) -> None:
        assert classify(5, None, 80) == "ok"
        assert classify(79, 100, 80) == "ok"
        assert classify(80, 100, 80) == "warn"
        assert classify(100, 100, 80) == "warn"
        assert classify(101, 100, 80) == "blocked"

    async def test_flag_off_means_no_limit(
        self,
        client,
        seeded,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        headers = await auth(seeded["owner_email"])
        for n in (2, 3, 4):
            assert (await add_camera(client, headers, n)).status_code == 201

    async def test_soft_warning_then_hard_block_with_clear_error(
        self,
        client,
        seeded,
        auth,
        session_factory,
        flags_on,  # noqa: ANN001
    ) -> None:
        headers = await auth(seeded["owner_email"])
        # Seeded org has 1 camera on the free plan (limit 2).
        second = await add_camera(client, headers, 2)
        assert second.status_code == 201
        assert second.headers["x-quota-warning"] == "cameras 2/2"
        third = await add_camera(client, headers, 3)
        assert third.status_code == 403
        detail = third.json()["detail"]
        assert detail["code"] == "quota_exceeded"
        assert detail["metric"] == "cameras" and detail["limit"] == 2 and detail["used"] == 2
        assert "Upgrade" in detail["message"]

    async def test_admin_override_lifts_and_expiry_restores(
        self,
        client,
        seeded,
        auth,
        session_factory,
        flags_on,  # noqa: ANN001
    ) -> None:
        owner = await auth(seeded["owner_email"])
        staff = await auth(seeded["staff_email"])
        await add_camera(client, owner, 2)
        assert (await add_camera(client, owner, 3)).status_code == 403

        url = f"/api/admin/orgs/{seeded['org_id']}/quota-overrides/cameras"
        put = await client.put(
            url, json={"limitValue": 4, "reason": "pilot customer"}, headers=staff
        )
        assert put.status_code == 200, put.text
        assert (await add_camera(client, owner, 3)).status_code == 201

        # An override is not available to tenant admins.
        denied = await client.put(url, json={"limitValue": 99, "reason": "x"}, headers=owner)
        assert denied.status_code == 403

        listing = (
            await client.get(f"/api/admin/orgs/{seeded['org_id']}/quota-overrides", headers=staff)
        ).json()
        assert [o["metric"] for o in listing["items"]] == ["cameras"]
        assert "nextCursor" in listing

        async with session_factory() as session:
            await session.execute(
                sa.text("UPDATE quota_overrides SET expires_at = :t"),
                {"t": datetime.now(UTC) - timedelta(hours=1)},
            )
            await session.commit()
        # Expired: back to the plan limit of 2 (3 cameras now exist), so a new one is blocked.
        assert (await add_camera(client, owner, 4)).status_code == 403

        assert (await client.delete(url, headers=staff)).status_code == 200
        assert (await client.delete(url, headers=staff)).status_code == 404
        activity = (await client.get("/api/admin/activity?feature=quota", headers=staff)).json()
        assert {"quota.override_set", "quota.override_removed"} <= {
            a["action"] for a in activity["items"]
        }

    async def test_unlimited_override(
        self,
        client,
        seeded,
        auth,
        session_factory,
        flags_on,  # noqa: ANN001
    ) -> None:
        owner = await auth(seeded["owner_email"])
        staff = await auth(seeded["staff_email"])
        url = f"/api/admin/orgs/{seeded['org_id']}/quota-overrides/cameras"
        await client.put(url, json={"limitValue": None, "reason": "enterprise"}, headers=staff)
        # max_cameras (5) still applies independently of the plan quota.
        for n in (2, 3, 4, 5):
            assert (await add_camera(client, owner, n)).status_code == 201

    async def test_monthly_counter_blocks_actions_and_vlm(
        self,
        client,
        seeded,
        session_factory,
        flags_on,  # noqa: ANN001
    ) -> None:
        accounting: Accounting = client._app.state.accounting  # type: ignore[attr-defined]
        org = seeded["org_id"]
        await accounting.meter.incr(org, "actions", 200, dimension="EMAIL")
        async with session_factory() as session:
            ok = await accounting.quotas.check(session, org, "actions", add=0)
            assert ok is not None and ok.state == "warn"
            over = await accounting.quotas.check(session, org, "actions", add=1)
            assert over is not None and over.state == "blocked"
            assert over.limit == 200 and over.plan_key == "free"

    async def test_vlm_block_key_published_for_inference(
        self,
        client,
        seeded,
        session_factory,
        flags_on,  # noqa: ANN001
    ) -> None:
        class FakeRedis:
            def __init__(self) -> None:
                self.keys: dict[str, str] = {}

            async def set(self, key, value, ex=None):  # noqa: ANN001
                self.keys[key] = value

            async def delete(self, key):  # noqa: ANN001
                self.keys.pop(key, None)

        accounting: Accounting = client._app.state.accounting  # type: ignore[attr-defined]
        org = seeded["org_id"]
        redis = FakeRedis()
        await accounting.meter.incr(org, "vlm_calls", 200)
        async with session_factory() as session:
            assert await accounting.flush(session, redis) == 1
        assert redis.keys == {RedisKeys.quota_block(org, "vlm_calls"): "1"}
        # An override raises the cap; re-evaluating clears the key.
        async with session_factory() as session:
            await session.execute(
                sa.text(
                    "INSERT INTO quota_overrides (id, org_id, metric, limit_value, reason, "
                    "created_at, updated_at) VALUES ('qov_1', :o, 'vlm_calls', 1000, 'x', "
                    ":t, :t)"
                ),
                {"o": org, "t": datetime.now(UTC)},
            )
            await session.commit()
            await accounting.quotas.sync_block_keys(session, redis, {org})
        assert redis.keys == {}

    async def test_orchestrator_blocks_actions_at_hard_limit(
        self,
        client,
        seeded,
        session_factory,
        flags_on,  # noqa: ANN001
    ) -> None:
        from visionpilot_core.enums import ActionType, EventStatus

        from app.models import Event, Trigger, TriggerAction
        from app.services.orchestrator import ActionOrchestrator

        accounting: Accounting = client._app.state.accounting  # type: ignore[attr-defined]
        org = seeded["org_id"]
        async with session_factory() as session:
            trigger = Trigger(
                org_id=org,
                source_id=seeded["source_id"],
                name="t",
                preset_id="person_in_zone",
                config={},
            )
            session.add(trigger)
            await session.flush()
            session.add(
                TriggerAction(
                    trigger_id=trigger.id,
                    type=ActionType.EMAIL,
                    config={"recipients": ["a@example.com"]},
                    position=0,
                )
            )
            event = Event(
                org_id=org,
                trigger_id=trigger.id,
                source_id=seeded["source_id"],
                status=EventStatus.CONFIRMED,
                summary="s",
                dedup_key="dk_1",
                confidence=0.9,
                captured_at=datetime.now(UTC),
            )
            session.add(event)
            await session.commit()
            event_id = event.id

        orchestrator = ActionOrchestrator()
        orchestrator.accounting = accounting
        await accounting.meter.incr(org, "actions", 200, dimension="EMAIL")
        async with session_factory() as session:
            assert await orchestrator.plan_deliveries(session, event_id) == 0

        # Without the quota flag the same event is dispatched and metered by channel.
        await set_flags(client, session_factory, ["feature.quotas"], on=False)
        async with session_factory() as session:
            assert await orchestrator.plan_deliveries(session, event_id) == 1
        assert accounting.meter.pending(org, "actions") == 201


# ---------------------------------------------------------------- billing


class TestBilling:
    async def test_flag_off_hides_everything(self, client, seeded, auth, provider) -> None:  # noqa: ANN001
        headers = await auth(seeded["owner_email"])
        assert (await client.get("/api/billing/plans", headers=headers)).status_code == 404
        assert (await post_webhook(client, event_body("e1"))).status_code == 404

    async def test_plans_are_paginated_and_checkout_returns_hosted_url(
        self,
        client,
        seeded,
        auth,
        session_factory,
        flags_on,
        provider,  # noqa: ANN001
    ) -> None:
        owner = await auth(seeded["owner_email"])
        plans = (await client.get("/api/billing/plans?limit=2", headers=owner)).json()
        assert [p["key"] for p in plans["items"]] == ["free", "pro"] and plans["nextCursor"]
        rest = (
            await client.get(
                f"/api/billing/plans?limit=2&cursor={plans['nextCursor']}", headers=owner
            )
        ).json()
        assert [p["key"] for p in rest["items"]] == ["business"] and rest["nextCursor"] is None

        # No price id configured yet: not purchasable.
        refused = await client.post("/api/billing/checkout", json={"planKey": "pro"}, headers=owner)
        assert refused.status_code == 409
        async with session_factory() as session:
            await session.execute(
                sa.update(Plan).where(Plan.key == "pro").values(processor_price_id="price_pro")
            )
            await session.commit()
        ok = await client.post("/api/billing/checkout", json={"planKey": "pro"}, headers=owner)
        assert ok.status_code == 200 and ok.json()["url"].startswith("https://")
        assert provider.checkouts[0]["org_id"] == seeded["org_id"]

        member = await auth(seeded["member_email"])
        forbidden = await client.post(
            "/api/billing/checkout", json={"planKey": "pro"}, headers=member
        )
        assert forbidden.status_code == 403

    async def test_portal_needs_a_customer(
        self,
        client,
        seeded,
        auth,
        session_factory,
        flags_on,
        provider,  # noqa: ANN001
    ) -> None:
        owner = await auth(seeded["owner_email"])
        assert (await client.post("/api/billing/portal", headers=owner)).status_code == 409
        await post_webhook(
            client,
            event_body("e_c", org_id=seeded["org_id"], plan_key="pro", customer_id="cus_1"),
        )
        portal = await client.post("/api/billing/portal", headers=owner)
        assert portal.status_code == 200 and "portal" in portal.json()["url"]

    async def test_webhook_updates_plan_and_is_idempotent(
        self,
        client,
        seeded,
        auth,
        session_factory,
        flags_on,
        provider,  # noqa: ANN001
    ) -> None:
        body = event_body(
            "evt_1",
            org_id=seeded["org_id"],
            plan_key="pro",
            customer_id="cus_1",
            subscription_id="sub_1",
        )
        first = await post_webhook(client, body)
        assert first.status_code == 200 and first.json()["status"] == "applied"
        again = await post_webhook(client, body)
        assert again.status_code == 200 and again.json()["status"] == "duplicate"

        async with session_factory() as session:
            state = (await session.execute(sa.select(OrgPlanState))).scalar_one()
            assert (state.plan_key, state.status, state.customer_id) == ("pro", "active", "cus_1")
            org = (
                await session.execute(
                    sa.select(Organization).where(Organization.id == seeded["org_id"])
                )
            ).scalar_one()
            assert org.plan == "pro"
            count = (await session.execute(sa.select(sa.func.count(BillingEvent.id)))).scalar_one()
            assert count == 1

        # The new plan's limits now apply.
        owner = await auth(seeded["owner_email"])
        state_body = (await client.get("/api/billing/state", headers=owner)).json()
        assert state_body["planKey"] == "pro" and state_body["hasCustomer"] is True

    async def test_bad_signature_stale_timestamp_and_garbage_rejected(
        self,
        client,
        seeded,
        session_factory,
        flags_on,
        provider,  # noqa: ANN001
    ) -> None:
        body = event_body("evt_x", org_id=seeded["org_id"], plan_key="pro")
        assert (await post_webhook(client, body, secret="wrong")).status_code == 400
        old = int(time.time()) - 3600
        assert (await post_webhook(client, body, ts=old)).status_code == 400
        assert (await client.post("/api/billing/webhooks/fake", content=body)).status_code == 400
        tampered = body.replace(b'"pro"', b'"business"')
        headers = signed_headers(SECRET, body, int(time.time()))
        assert (
            await client.post("/api/billing/webhooks/fake", content=tampered, headers=headers)
        ).status_code == 400
        wrong_provider = await client.post("/api/billing/webhooks/stripe", content=body)
        assert wrong_provider.status_code == 404
        async with session_factory() as session:
            assert (
                await session.execute(sa.select(sa.func.count(OrgPlanState.org_id)))
            ).scalar_one() == 0
            assert (
                await session.execute(sa.select(sa.func.count(BillingEvent.id)))
            ).scalar_one() == 0

    async def test_cancel_past_due_stale_and_unknown_plan(
        self,
        client,
        seeded,
        session_factory,
        flags_on,
        provider,  # noqa: ANN001
    ) -> None:
        org = seeded["org_id"]
        now = int(time.time())
        await post_webhook(
            client, event_body("e1", org_id=org, plan_key="pro", customer_id="c", created=now)
        )

        async def state() -> tuple[str, str]:
            async with session_factory() as session:
                row = (await session.execute(sa.select(OrgPlanState))).scalar_one()
                return row.plan_key, row.status

        # Event with only a customer id resolves the org from the stored state.
        r = await post_webhook(
            client,
            event_body("e2", kind="subscription.past_due", customer_id="c", created=now + 10),
        )
        assert r.json()["status"] == "applied" and await state() == ("pro", "past_due")

        stale = await post_webhook(
            client, event_body("e3", org_id=org, plan_key="business", created=now - 100)
        )
        assert stale.json()["status"] == "ignored" and await state() == ("pro", "past_due")

        unknown = await post_webhook(
            client, event_body("e4", org_id=org, plan_key="platinum", created=now + 20)
        )
        assert unknown.json()["status"] == "ignored" and await state() == ("pro", "past_due")

        canceled = await post_webhook(
            client,
            event_body("e5", kind="subscription.canceled", org_id=org, created=now + 30),
        )
        assert canceled.json()["status"] == "applied" and await state() == ("free", "canceled")

    async def test_unknown_org_is_recorded_but_changes_nothing(
        self,
        client,
        session_factory,
        flags_on,
        provider,  # noqa: ANN001
    ) -> None:
        r = await post_webhook(client, event_body("e1", org_id="org_nope", plan_key="pro"))
        assert r.json()["status"] == "ignored"
        async with session_factory() as session:
            assert (
                await session.execute(sa.select(sa.func.count(OrgPlanState.org_id)))
            ).scalar_one() == 0

    async def test_admin_billing_events_list(
        self,
        client,
        seeded,
        auth,
        session_factory,
        flags_on,
        provider,  # noqa: ANN001
    ) -> None:
        for i in range(3):
            await post_webhook(
                client,
                event_body(
                    f"e{i}", org_id=seeded["org_id"], plan_key="pro", created=int(time.time()) + i
                ),
            )
        staff = await auth(seeded["staff_email"])
        page = (await client.get("/api/admin/billing/events?limit=2", headers=staff)).json()
        assert len(page["items"]) == 2 and page["nextCursor"]
        nxt = (
            await client.get(
                f"/api/admin/billing/events?limit=2&cursor={page['nextCursor']}", headers=staff
            )
        ).json()
        assert len(nxt["items"]) == 1 and nxt["nextCursor"] is None
        owner = await auth(seeded["owner_email"])
        assert (await client.get("/api/admin/billing/events", headers=owner)).status_code == 403

    def test_no_card_data_columns(self) -> None:
        banned = (
            "card_",
            "_card",
            "pan_",
            "cvc",
            "cvv",
            "expiry",
            "exp_month",
            "exp_year",
            "last4",
        )
        for table in Base.metadata.tables.values():
            for column in table.columns:
                assert not any(b in column.name for b in banned), (table.name, column.name)


class TestStripeAdapter:
    def _signed(self, payload: bytes, ts: int | None = None, secret: str = SECRET) -> dict:
        ts = ts or int(time.time())
        return {"stripe-signature": f"t={ts},v1={sign(secret, ts, payload)}"}

    def test_verifies_and_maps_subscription_event(self) -> None:
        payload = json.dumps(
            {
                "id": "evt_s1",
                "type": "customer.subscription.updated",
                "created": 1_800_000_000,
                "data": {
                    "object": {
                        "id": "sub_9",
                        "customer": "cus_9",
                        "status": "active",
                        "current_period_end": 1_802_000_000,
                        "metadata": {"org_id": "org_1", "plan_key": "pro"},
                    }
                },
            }
        ).encode()
        adapter = StripeAdapter("sk_test", SECRET, tolerance_seconds=10**9)
        event = adapter.verify_webhook(payload, self._signed(payload, ts=1_800_000_000))
        assert (event.kind, event.org_id, event.plan_key, event.customer_id) == (
            "subscription.active",
            "org_1",
            "pro",
            "cus_9",
        )
        assert event.current_period_end is not None

    def test_rejects_bad_signatures(self) -> None:
        adapter = StripeAdapter("sk_test", SECRET)
        payload = b"{}"
        with pytest.raises(SignatureError):
            adapter.verify_webhook(payload, {})
        with pytest.raises(SignatureError):
            adapter.verify_webhook(payload, self._signed(payload, secret="other"))
        with pytest.raises(SignatureError):
            adapter.verify_webhook(payload, self._signed(payload, ts=1))
        with pytest.raises(SignatureError):
            StripeAdapter("sk_test", "").verify_webhook(payload, self._signed(payload))

    def test_event_mapping(self) -> None:
        def ev(kind: str, **obj):  # noqa: ANN003, ANN202
            return parse_event({"id": "e", "type": kind, "created": 1, "data": {"object": obj}})

        assert ev("customer.subscription.deleted", status="active").kind == "subscription.canceled"
        assert (
            ev("customer.subscription.updated", status="past_due").kind == "subscription.past_due"
        )
        assert ev("customer.subscription.updated", status="paused").kind == "ignored"
        assert ev("invoice.payment_failed", customer="c").kind == "subscription.past_due"
        assert ev("charge.refunded").kind == "ignored"
        done = ev(
            "checkout.session.completed",
            client_reference_id="org_1",
            customer="cus",
            subscription="sub",
            metadata={"plan_key": "pro"},
        )
        assert (done.org_id, done.plan_key, done.subscription_id) == ("org_1", "pro", "sub")

    async def test_checkout_and_portal_use_injected_transport(self) -> None:
        calls: list[tuple[str, dict]] = []

        async def post(path, form, key):  # noqa: ANN001
            calls.append((path, form))
            return {"id": "cs_1", "url": "https://checkout.stripe.example/cs_1"}

        adapter = StripeAdapter("sk_test", SECRET, post=post)
        hosted = await adapter.create_checkout_session(
            org_id="org_1",
            plan_key="pro",
            price_id="price_1",
            customer_id=None,
            success_url="https://app.example/ok",
            cancel_url="https://app.example/no",
        )
        assert hosted.url.startswith("https://checkout.stripe.example")
        path, form = calls[0]
        assert path == "/checkout/sessions" and form["client_reference_id"] == "org_1"
        assert form["line_items[0][price]"] == "price_1"
        # Only ids and URLs are sent: no card fields exist in the request.
        assert not any("card" in k for k in form)
        await adapter.create_portal_session(customer_id="cus_1", return_url="https://app.example")
        assert calls[1][0] == "/billing_portal/sessions"


# ---------------------------------------------------------------- cost


def result(org: str, source: str, trigger: str, *usage: ModelUsage) -> InferenceResult:
    return InferenceResult(
        org_id=org,
        source_id=source,
        trigger_id=trigger,
        captured_at_ms=1,
        deepest_stage="STAGE_3_VLM",
        frame_key="k",
        frame_width=10,
        frame_height=10,
        model_usage=list(usage),
    )


class TestCost:
    async def test_records_cost_and_meters_frames_and_vlm_calls(
        self,
        client,
        seeded,
        session_factory,
        flags_on,  # noqa: ANN001
    ) -> None:
        accounting: Accounting = client._app.state.accounting  # type: ignore[attr-defined]
        org, src = seeded["org_id"], seeded["source_id"]
        async with session_factory() as session:
            await accounting.record_inference(
                session,
                result(
                    org,
                    src,
                    "trg_a",
                    ModelUsage(kind="detect", cost_micros=100),
                    ModelUsage(kind="vlm", binding_id="mb_1", cost_micros=2400),
                ),
            )
            await session.commit()
            rows = (await session.execute(sa.select(ModelCost))).scalars().all()
            assert sorted((r.kind, r.cost_micros, r.source_id, r.trigger_id) for r in rows) == [
                ("detect", 100, src, "trg_a"),
                ("vlm", 2400, src, "trg_a"),
            ]
        assert accounting.meter.pending(org, "frames") == 1
        assert accounting.meter.pending(org, "vlm_calls") == 1

    async def test_flags_off_records_nothing(
        self,
        client,
        seeded,
        session_factory,  # noqa: ANN001
    ) -> None:
        accounting: Accounting = client._app.state.accounting  # type: ignore[attr-defined]
        async with session_factory() as session:
            await accounting.record_inference(
                session,
                result(
                    seeded["org_id"],
                    seeded["source_id"],
                    "t",
                    ModelUsage(kind="vlm", cost_micros=5),
                ),
            )
            await session.commit()
            assert (await session.execute(sa.select(sa.func.count(ModelCost.id)))).scalar_one() == 0
        assert accounting.meter.pending(seeded["org_id"], "vlm_calls") == 0

    async def test_margin_report_and_breakdown(
        self,
        client,
        seeded,
        auth,
        session_factory,
        flags_on,  # noqa: ANN001
    ) -> None:
        staff = await auth(seeded["staff_email"])
        accounting: Accounting = client._app.state.accounting  # type: ignore[attr-defined]
        async with session_factory() as session:
            await ensure_default_plans(session)
            await session.execute(
                sa.update(Organization)
                .where(Organization.id == seeded["org_id"])
                .values(plan="pro")
            )
            await session.commit()
            for org, trig, micros in (
                (seeded["org_id"], "trg_a", 3_000_000),
                (seeded["org_id"], "trg_b", 1_000_000),
                (seeded["other_org_id"], "trg_c", 500_000),
            ):
                await accounting.record_inference(
                    session,
                    result(
                        org, seeded["source_id"], trig, ModelUsage(kind="vlm", cost_micros=micros)
                    ),
                )
            await session.commit()

        page = (await client.get("/api/admin/cost/margin?limit=1", headers=staff)).json()
        assert len(page["items"]) == 1 and page["nextCursor"]
        more = (
            await client.get(
                f"/api/admin/cost/margin?limit=1&cursor={page['nextCursor']}", headers=staff
            )
        ).json()
        assert more["nextCursor"] is None
        by_org = {i["orgId"]: i for i in [*page["items"], *more["items"]]}
        demo = by_org[seeded["org_id"]]
        assert demo["costMicros"] == 4_000_000
        assert demo["revenueMicros"] == 4900 * 10_000
        assert demo["marginMicros"] == 49_000_000 - 4_000_000
        assert by_org[seeded["other_org_id"]]["marginMicros"] == -500_000

        by_trigger = (
            await client.get(
                f"/api/admin/cost/breakdown?orgId={seeded['org_id']}&groupBy=trigger", headers=staff
            )
        ).json()
        assert {i["key"]: i["costMicros"] for i in by_trigger["items"]} == {
            "trg_a": 3_000_000,
            "trg_b": 1_000_000,
        }
        by_camera = (
            await client.get(
                f"/api/admin/cost/breakdown?orgId={seeded['org_id']}&groupBy=camera", headers=staff
            )
        ).json()
        assert by_camera["items"][0]["key"] == seeded["source_id"]
        assert by_camera["items"][0]["costMicros"] == 4_000_000

        assert (
            await client.get("/api/admin/cost/margin?period=2026", headers=staff)
        ).status_code == 422
        owner = await auth(seeded["owner_email"])
        assert (await client.get("/api/admin/cost/margin", headers=owner)).status_code == 403

    async def test_admin_plan_edit_changes_limits_and_is_audited(
        self,
        client,
        seeded,
        auth,
        session_factory,
        flags_on,  # noqa: ANN001
    ) -> None:
        staff = await auth(seeded["staff_email"])
        plans = (await client.get("/api/admin/plans", headers=staff)).json()
        assert [p["key"] for p in plans["items"]] == ["free", "pro", "business"]
        update = await client.put(
            "/api/admin/plans/free",
            json={
                "name": "Free",
                "priceCents": 0,
                "softThresholdPct": 50,
                "limits": {"cameras": 3},
                "reason": "raise trial",
            },
            headers=staff,
        )
        assert update.status_code == 200 and update.json()["limits"] == {"cameras": 3}
        bad = await client.put(
            "/api/admin/plans/free",
            json={"name": "Free", "limits": {"widgets": 3}, "reason": "x"},
            headers=staff,
        )
        assert bad.status_code == 422
        owner = await auth(seeded["owner_email"])
        for n in (2, 3):
            assert (await add_camera(client, owner, n)).status_code == 201
        assert (await add_camera(client, owner, 4)).status_code == 403
        audit = (await client.get("/api/admin/activity?feature=plan", headers=staff)).json()
        assert audit["items"][0]["action"] == "plan.updated"
        assert audit["items"][0]["metadata"]["old"]["limits"]["cameras"] == 2

    async def test_admin_org_usage(
        self,
        client,
        seeded,
        auth,
        session_factory,
        flags_on,  # noqa: ANN001
    ) -> None:
        staff = await auth(seeded["staff_email"])
        ok = await client.get(f"/api/admin/orgs/{seeded['org_id']}/usage", headers=staff)
        assert ok.status_code == 200 and ok.json()["quotasEnabled"] is True
        missing = await client.get("/api/admin/orgs/org_none/usage", headers=staff)
        assert missing.status_code == 404
        _ = CameraSource, UsageMeter  # models exercised via the endpoints above
