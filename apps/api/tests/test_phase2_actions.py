"""WEBHOOK, PUSH and VOICE through the API: flags, routes, org scoping, runtime, orchestrator.

No push service, Twilio or customer endpoint is involved. Outbound HTTP goes to a fake sender, so
this proves our request building, flag gating and bookkeeping, not delivery to real services.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from cryptography.hazmat.primitives.asymmetric import ec
from httpx import AsyncClient
from visionpilot_core.actions import set_action_runtime
from visionpilot_core.devices.adapters import HttpRequest, HttpResponse
from visionpilot_core.enums import (
    ActionTier,
    ActionType,
    DeliveryStatus,
    EventStatus,
    PipelineStage,
)
from visionpilot_core.webpush import VapidKeys, _public_bytes, b64url_encode

from app import config as config_module
from app.models import (
    ActionDelivery,
    AuditLog,
    Event,
    PushSubscription,
    Trigger,
    TriggerAction,
    VoiceConsent,
    VoiceQuotaCounter,
)
from app.services.action_runtime import ActionRuntimeService
from app.services.flags import ensure_defaults
from app.services.orchestrator import ActionOrchestrator

VAPID = VapidKeys.generate()


class FakeSender:
    def __init__(self) -> None:
        self.status = 201
        self.requests: list[HttpRequest] = []

    async def __call__(self, request: HttpRequest) -> HttpResponse:
        self.requests.append(request)
        return HttpResponse(status=self.status)


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch):  # noqa: ANN201
    monkeypatch.setenv("VAPID_PRIVATE_KEY", VAPID.private_b64)
    monkeypatch.setenv("PUSH_ENDPOINT_HOST_SUFFIXES", "example.net,push.test")
    monkeypatch.setenv("VOICE_MAX_CALLS_PER_HOUR", "2")
    monkeypatch.setenv("VOICE_MONTHLY_CAP", "3")
    config_module.get_settings.cache_clear()
    yield
    config_module.get_settings.cache_clear()
    set_action_runtime(None)


@pytest.fixture
def sender() -> FakeSender:
    return FakeSender()


@pytest.fixture
def runtime(client: AsyncClient, sender: FakeSender) -> ActionRuntimeService:
    service = ActionRuntimeService(client._app.state.flags, sender)  # type: ignore[attr-defined]
    set_action_runtime(service)
    return service


async def _flags(client: AsyncClient, session_factory, keys: list[str], on: bool) -> None:  # noqa: ANN001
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
async def flags_on(client: AsyncClient, session_factory):  # noqa: ANN001, ANN201
    await _flags(
        client, session_factory, ["feature.push", "feature.voice", "feature.webhooks"], True
    )


def _subscription(endpoint: str = "https://push.example.net/sub/1") -> dict:
    ua = ec.generate_private_key(ec.SECP256R1())
    return {
        "endpoint": endpoint,
        "keys": {
            "p256dh": b64url_encode(_public_bytes(ua.public_key())),
            "auth": b64url_encode(b"0123456789abcdef"),
        },
        "userAgent": "pytest",
    }


# ---------------------------------------------------------------- push routes


class TestPushRoutes:
    async def test_404_while_flag_off(self, client: AsyncClient, seeded: dict, auth) -> None:
        member = await auth(seeded["member_email"])
        assert (await client.get("/api/push/subscriptions", headers=member)).status_code == 404
        assert (await client.get("/api/push/public-key", headers=member)).status_code == 404

    async def test_public_key(self, client: AsyncClient, seeded: dict, auth, flags_on) -> None:
        member = await auth(seeded["member_email"])
        response = await client.get("/api/push/public-key", headers=member)
        assert response.json() == {"publicKey": VAPID.public_b64}

    async def test_subscribe_list_hides_endpoint_and_is_idempotent(
        self, client: AsyncClient, seeded: dict, auth, flags_on, session_factory
    ) -> None:
        member = await auth(seeded["member_email"])
        body = _subscription()
        first = await client.post("/api/push/subscriptions", headers=member, json=body)
        assert first.status_code == 201, first.text
        again = await client.post("/api/push/subscriptions", headers=member, json=body)
        assert again.json()["id"] == first.json()["id"]

        listing = (await client.get("/api/push/subscriptions", headers=member)).json()
        assert [i["id"] for i in listing["items"]] == [first.json()["id"]]
        assert listing["items"][0]["service"] == "push.example.net"
        assert "endpoint" not in listing["items"][0] and "keys" not in listing["items"][0]

        async with session_factory() as session:
            stored = (await session.execute(sa.select(PushSubscription))).scalar_one()
            assert stored.auth_encrypted != body["keys"]["auth"]
            audited = (
                (
                    await session.execute(
                        sa.select(AuditLog).where(AuditLog.action == "push.subscribed")
                    )
                )
                .scalars()
                .all()
            )
            assert audited

    @pytest.mark.parametrize(
        "endpoint",
        ["http://push.example.net/x", "https://127.0.0.1/x", "https://u:p@push.example.net/x"],
    )
    async def test_unsafe_endpoints_refused(
        self, client: AsyncClient, seeded: dict, auth, flags_on, endpoint: str
    ) -> None:
        member = await auth(seeded["member_email"])
        response = await client.post(
            "/api/push/subscriptions", headers=member, json=_subscription(endpoint)
        )
        assert response.status_code == 400

    @pytest.mark.parametrize(
        "endpoint",
        ["https://evil.example.com/x", "https://example.net.evil.io/x", "https://notexample.net/x"],
    )
    async def test_endpoint_host_must_match_allow_list(
        self, client: AsyncClient, seeded: dict, auth, flags_on, endpoint: str
    ) -> None:
        member = await auth(seeded["member_email"])
        response = await client.post(
            "/api/push/subscriptions", headers=member, json=_subscription(endpoint)
        )
        assert response.status_code == 400

    async def test_default_allow_list_accepts_real_push_services(
        self, client: AsyncClient, seeded: dict, auth, flags_on, monkeypatch
    ) -> None:
        monkeypatch.delenv("PUSH_ENDPOINT_HOST_SUFFIXES")
        config_module.get_settings.cache_clear()
        member = await auth(seeded["member_email"])
        for endpoint, code in (
            ("https://fcm.googleapis.com/fcm/send/abc", 201),
            ("https://updates.push.services.mozilla.com/wpush/v2/abc", 201),
            ("https://push.example.net/x", 400),
        ):
            response = await client.post(
                "/api/push/subscriptions", headers=member, json=_subscription(endpoint)
            )
            assert response.status_code == code, endpoint

    async def test_bad_keys_refused(
        self, client: AsyncClient, seeded: dict, auth, flags_on
    ) -> None:
        member = await auth(seeded["member_email"])
        body = _subscription()
        body["keys"]["auth"] = b64url_encode(b"x" * 20)
        assert (
            await client.post("/api/push/subscriptions", headers=member, json=body)
        ).status_code == 400

    async def test_scoping_and_pagination(
        self, client: AsyncClient, seeded: dict, auth, flags_on
    ) -> None:
        owner = await auth(seeded["owner_email"])
        member = await auth(seeded["member_email"])
        intruder = await auth(seeded["intruder_email"])
        ids = []
        for n in range(3):
            r = await client.post(
                "/api/push/subscriptions",
                headers=member,
                json=_subscription(f"https://push.example.net/sub/{n}"),
            )
            ids.append(r.json()["id"])
        await client.post(
            "/api/push/subscriptions",
            headers=owner,
            json=_subscription("https://push.example.net/owner"),
        )

        page1 = (await client.get("/api/push/subscriptions?limit=2", headers=owner)).json()
        assert len(page1["items"]) == 2 and page1["nextCursor"]
        page2 = (
            await client.get(
                f"/api/push/subscriptions?limit=2&cursor={page1['nextCursor']}", headers=owner
            )
        ).json()
        seen = [i["id"] for i in page1["items"] + page2["items"]]
        assert len(seen) == 4 == len(set(seen)) and page2["nextCursor"] is None

        # A member sees only their own; another org sees nothing and cannot delete.
        own = (await client.get("/api/push/subscriptions", headers=member)).json()["items"]
        assert len(own) == 3
        assert (await client.get("/api/push/subscriptions", headers=intruder)).json()["items"] == []
        assert (
            await client.delete(f"/api/push/subscriptions/{ids[0]}", headers=intruder)
        ).status_code == 404
        # The same endpoint registered from another org is refused without revealing the owner.
        clash = await client.post(
            "/api/push/subscriptions",
            headers=intruder,
            json=_subscription("https://push.example.net/sub/0"),
        )
        assert clash.status_code == 409
        assert (
            await client.delete(f"/api/push/subscriptions/{ids[0]}", headers=member)
        ).status_code == 200

    async def test_member_cannot_delete_a_colleagues_subscription(
        self, client: AsyncClient, seeded: dict, auth, flags_on
    ) -> None:
        owner = await auth(seeded["owner_email"])
        member = await auth(seeded["member_email"])
        sub = (
            await client.post("/api/push/subscriptions", headers=owner, json=_subscription())
        ).json()
        assert (
            await client.delete(f"/api/push/subscriptions/{sub['id']}", headers=member)
        ).status_code == 404


# ---------------------------------------------------------------- push runtime


class TestPushRuntime:
    async def _sub(self, client: AsyncClient, headers: dict, n: int = 1) -> str:
        r = await client.post(
            "/api/push/subscriptions",
            headers=headers,
            json=_subscription(f"https://push.example.net/sub/{n}"),
        )
        return r.json()["id"]

    async def test_sends_encrypted_vapid_request(
        self, client: AsyncClient, seeded: dict, auth, flags_on, runtime, sender: FakeSender
    ) -> None:
        member = await auth(seeded["member_email"])
        await self._sub(client, member)
        outcome = await runtime.push_send(seeded["org_id"], "*", {"title": "t", "body": "b"})
        assert outcome.sent == 1
        request = sender.requests[0]
        assert request.headers["Content-Encoding"] == "aes128gcm"
        assert request.headers["Authorization"].startswith("vapid t=")
        assert request.url == "https://push.example.net/sub/1"

    @pytest.mark.parametrize("status", [404, 410])
    async def test_gone_subscription_is_deleted(
        self,
        client: AsyncClient,
        seeded: dict,
        auth,
        flags_on,
        runtime,
        sender: FakeSender,
        session_factory,
        status: int,
    ) -> None:
        member = await auth(seeded["member_email"])
        await self._sub(client, member)
        sender.status = status
        outcome = await runtime.push_send(seeded["org_id"], "*", {"title": "t"})
        assert outcome.removed == 1 and outcome.sent == 0
        async with session_factory() as session:
            assert (await session.execute(sa.select(PushSubscription))).first() is None

    async def test_server_error_keeps_subscription(
        self,
        client: AsyncClient,
        seeded: dict,
        auth,
        flags_on,
        runtime,
        sender: FakeSender,
        session_factory,
    ) -> None:
        member = await auth(seeded["member_email"])
        await self._sub(client, member)
        sender.status = 503
        outcome = await runtime.push_send(seeded["org_id"], "*", {"title": "t"})
        assert outcome.transient == 1
        async with session_factory() as session:
            assert (await session.execute(sa.select(PushSubscription))).first() is not None

    async def test_other_orgs_subscriptions_are_never_used(
        self, client: AsyncClient, seeded: dict, auth, flags_on, runtime, sender: FakeSender
    ) -> None:
        await self._sub(client, await auth(seeded["intruder_email"]))
        outcome = await runtime.push_send(seeded["org_id"], "*", {"title": "t"})
        assert outcome.subscriptions == 0 and sender.requests == []

    async def test_test_endpoint(
        self, client: AsyncClient, seeded: dict, auth, flags_on, runtime, sender: FakeSender
    ) -> None:
        member = await auth(seeded["member_email"])
        assert (await client.post("/api/push/test", headers=member)).status_code == 502
        await self._sub(client, member)
        assert (await client.post("/api/push/test", headers=member)).status_code == 200


# ---------------------------------------------------------------- voice consent


class TestVoiceConsent:
    def _body(self, **over) -> dict:  # noqa: ANN003
        body = {
            "phone": "+2348012345678",
            "holderName": "Ada",
            "evidence": "Signed form",
            "confirmConsentObtained": True,
        }
        body.update(over)
        return body

    async def test_flag_and_roles(self, client: AsyncClient, seeded: dict, auth) -> None:
        owner = await auth(seeded["owner_email"])
        assert (await client.get("/api/voice/consents", headers=owner)).status_code == 404

    async def test_admin_only(self, client: AsyncClient, seeded: dict, auth, flags_on) -> None:
        member = await auth(seeded["member_email"])
        assert (await client.get("/api/voice/consents", headers=member)).status_code == 403
        assert (
            await client.post("/api/voice/consents", headers=member, json=self._body())
        ).status_code == 403

    async def test_grant_validate_duplicate_revoke(
        self, client: AsyncClient, seeded: dict, auth, flags_on, session_factory
    ) -> None:
        owner = await auth(seeded["owner_email"])
        assert (
            await client.post("/api/voice/consents", headers=owner, json=self._body(phone="0801"))
        ).status_code == 422
        assert (
            await client.post(
                "/api/voice/consents", headers=owner, json=self._body(confirmConsentObtained=False)
            )
        ).status_code == 400
        created = await client.post("/api/voice/consents", headers=owner, json=self._body())
        assert created.status_code == 201, created.text
        assert (
            await client.post("/api/voice/consents", headers=owner, json=self._body())
        ).status_code == 409

        revoked = await client.delete(f"/api/voice/consents/{created.json()['id']}", headers=owner)
        assert revoked.json()["revokedAt"] is not None
        # Record is kept as evidence, and the number can be consented again.
        assert (
            await client.post("/api/voice/consents", headers=owner, json=self._body())
        ).status_code == 201
        listing = (await client.get("/api/voice/consents", headers=owner)).json()["items"]
        assert len(listing) == 2
        active = (await client.get("/api/voice/consents?active_only=true", headers=owner)).json()
        assert len(active["items"]) == 1
        async with session_factory() as session:
            actions = {row.action for row in (await session.execute(sa.select(AuditLog))).scalars()}
            assert {"voice.consent_granted", "voice.consent_revoked"} <= actions

    async def test_org_scoping_and_pagination(
        self, client: AsyncClient, seeded: dict, auth, flags_on
    ) -> None:
        owner = await auth(seeded["owner_email"])
        intruder = await auth(seeded["intruder_email"])
        ids = []
        for n in range(3):
            r = await client.post(
                "/api/voice/consents", headers=owner, json=self._body(phone=f"+234801234567{n}")
            )
            ids.append(r.json()["id"])
        page1 = (await client.get("/api/voice/consents?limit=2", headers=owner)).json()
        assert len(page1["items"]) == 2 and page1["nextCursor"]
        page2 = (
            await client.get(f"/api/voice/consents?cursor={page1['nextCursor']}", headers=owner)
        ).json()
        assert len(page2["items"]) == 1
        assert (await client.get("/api/voice/consents", headers=intruder)).json()["items"] == []
        assert (
            await client.delete(f"/api/voice/consents/{ids[0]}", headers=intruder)
        ).status_code == 404


class TestVoiceRuntime:
    async def _consent(self, session_factory, org_id: str, phone: str = "+2348012345678") -> None:  # noqa: ANN001
        async with session_factory() as session:
            session.add(
                VoiceConsent(org_id=org_id, phone=phone, holder_name="Ada", evidence="form")
            )
            await session.commit()

    async def test_consent_required_then_revoked(
        self, client: AsyncClient, seeded: dict, runtime, session_factory
    ) -> None:
        now = datetime.now(UTC)
        phone = "+2348012345678"
        assert "consent" in (await runtime.voice_refusal(seeded["org_id"], phone, now) or "")
        await self._consent(session_factory, seeded["org_id"])
        assert await runtime.voice_refusal(seeded["org_id"], phone, now) is None
        # Consent is per organisation.
        assert await runtime.voice_refusal(seeded["other_org_id"], phone, now) is not None
        async with session_factory() as session:
            await session.execute(sa.update(VoiceConsent).values(revoked_at=now))
            await session.commit()
        assert await runtime.voice_refusal(seeded["org_id"], phone, now) is not None

    async def test_hourly_bucket_and_monthly_cap(
        self, client: AsyncClient, seeded: dict, runtime, session_factory
    ) -> None:
        await self._consent(session_factory, seeded["org_id"])
        org, phone = seeded["org_id"], "+2348012345678"
        day = datetime(2026, 9, 20, 12, 0, tzinfo=UTC)
        # Three calls on different days use the monthly cap (3) without touching the hourly one.
        for offset in range(3):
            assert await runtime.voice_refusal(org, phone, day + timedelta(days=offset)) is None
        refusal = await runtime.voice_refusal(org, phone, day + timedelta(days=4))
        assert "Monthly" in (refusal or "")
        # A new month starts clean. Two calls fill the hourly bucket (2), the third is refused.
        october = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
        assert await runtime.voice_refusal(org, phone, october) is None
        assert await runtime.voice_refusal(org, phone, october + timedelta(minutes=5)) is None
        refusal = await runtime.voice_refusal(org, phone, october + timedelta(minutes=10))
        assert "Hourly" in (refusal or "")
        # The next hour has room again, and old hourly rows are pruned.
        assert await runtime.voice_refusal(org, phone, october + timedelta(hours=1)) is None
        async with session_factory() as session:
            buckets = (
                (
                    await session.execute(
                        sa.select(VoiceQuotaCounter.bucket).where(VoiceQuotaCounter.org_id == org)
                    )
                )
                .scalars()
                .all()
            )
        assert "h2026100112" not in buckets and "h2026100113" in buckets

    async def test_refused_monthly_does_not_burn_an_hourly_slot(
        self, client: AsyncClient, seeded: dict, runtime, session_factory
    ) -> None:
        await self._consent(session_factory, seeded["org_id"])
        org, phone = seeded["org_id"], "+2348012345678"
        day = datetime(2026, 9, 20, 12, 0, tzinfo=UTC)
        for offset in range(3):
            assert await runtime.voice_refusal(org, phone, day + timedelta(days=offset)) is None
        late = day + timedelta(days=5)
        for _ in range(4):
            assert "Monthly" in (await runtime.voice_refusal(org, phone, late) or "")
        async with session_factory() as session:
            counted = (
                await session.execute(
                    sa.select(VoiceQuotaCounter.count).where(
                        VoiceQuotaCounter.org_id == org, VoiceQuotaCounter.bucket == "h2026092512"
                    )
                )
            ).scalar_one_or_none()
        assert counted is None

    async def test_concurrent_deliveries_cannot_exceed_caps(
        self,
        client: AsyncClient,
        seeded: dict,
        runtime,
        tmp_path,
        monkeypatch,  # noqa: ANN001
    ) -> None:
        """Real concurrent connections: a file database, because the shared in-memory test
        connection would serialise every session onto one transaction."""
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from app import db as db_module
        from app.models import Base, Organization

        engine = create_async_engine(
            f"sqlite+aiosqlite:///{tmp_path}/quota.db", connect_args={"timeout": 30}
        )
        factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        org = "org_concurrent"
        phone = "+2348012345678"
        async with factory() as session:
            session.add(Organization(id=org, name="Race", slug="race"))
            await session.flush()
            session.add(VoiceConsent(org_id=org, phone=phone, holder_name="Ada", evidence="form"))
            await session.commit()
        monkeypatch.setattr(db_module, "get_session_factory", lambda: factory)
        try:
            now = datetime(2026, 9, 23, 12, 0, tzinfo=UTC)
            results = await asyncio.gather(
                *(runtime.voice_refusal(org, phone, now) for _ in range(12)),
                return_exceptions=True,
            )
            errors = [r for r in results if isinstance(r, BaseException)]
            assert not errors, errors
            assert sum(1 for r in results if r is None) == 2  # hourly cap of 2
            async with factory() as session:
                rows = (
                    await session.execute(
                        sa.select(VoiceQuotaCounter.bucket, VoiceQuotaCounter.count).where(
                            VoiceQuotaCounter.org_id == org
                        )
                    )
                ).all()
            assert {bucket: count for bucket, count in rows} == {
                "h2026092312": 2,
                "m202609": 2,
            }
        finally:
            await engine.dispose()


# ---------------------------------------------------------------- triggers and orchestrator


class TestTriggerActions:
    async def _trigger(self, client: AsyncClient, owner: dict, seeded: dict) -> str:
        created = await client.post(
            "/api/triggers",
            headers=owner,
            json={
                "sourceId": seeded["source_id"],
                "name": "t",
                "presetId": "person_in_zone",
                "zoneIds": [],
            },
        )
        return created.json()["id"]

    async def test_flag_gates_adding_actions(
        self, client: AsyncClient, seeded: dict, auth, session_factory
    ) -> None:
        owner = await auth(seeded["owner_email"])
        trigger_id = await self._trigger(client, owner, seeded)
        body = {"type": "WEBHOOK", "config": {"url": "https://example.com/hook"}}
        off = await client.post(f"/api/triggers/{trigger_id}/actions", headers=owner, json=body)
        assert off.status_code == 400 and "not enabled" in off.json()["detail"]

        await _flags(client, session_factory, ["feature.webhooks"], True)
        on = await client.post(f"/api/triggers/{trigger_id}/actions", headers=owner, json=body)
        assert on.status_code == 201, on.text
        assert on.json()["tier"] == "NOTIFY"

    async def test_config_validation(
        self, client: AsyncClient, seeded: dict, auth, flags_on
    ) -> None:
        owner = await auth(seeded["owner_email"])
        trigger_id = await self._trigger(client, owner, seeded)
        for body in (
            {"type": "WEBHOOK", "config": {"url": "http://example.com/hook"}},
            {"type": "VOICE", "config": {"recipients": ["12345"]}},
        ):
            r = await client.post(f"/api/triggers/{trigger_id}/actions", headers=owner, json=body)
            assert r.status_code == 422, r.text
        ok = await client.post(
            f"/api/triggers/{trigger_id}/actions",
            headers=owner,
            json={"type": "PUSH", "config": {}, "includeThumbnail": False},
        )
        assert ok.status_code == 201, ok.text

    async def test_catalog_lists_new_actions_as_available(
        self, client: AsyncClient, seeded: dict, auth
    ) -> None:
        member = await auth(seeded["member_email"])
        actions = (await client.get("/api/catalog/actions", headers=member)).json()["actions"]
        by_type = {a["type"]: a for a in actions}
        for kind in ("WEBHOOK", "PUSH", "VOICE"):
            assert by_type[kind]["available"] is True
            assert by_type[kind]["configJsonSchema"]["properties"]


class TestOrchestratorIntegration:
    async def test_webhook_delivery_end_to_end(
        self,
        client: AsyncClient,
        seeded: dict,
        flags_on,
        runtime,
        sender: FakeSender,
        session_factory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("NOTIFICATIONS_DRY_RUN", "false")
        sender.status = 200
        async with session_factory() as session:
            trigger = Trigger(
                org_id=seeded["org_id"],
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
                    type=ActionType.WEBHOOK,
                    tier=ActionTier.NOTIFY,
                    config={"url": "https://example.com/hook"},
                    include_thumbnail=False,
                    escalate_after_seconds=None,
                )
            )
            event = Event(
                org_id=seeded["org_id"],
                source_id=seeded["source_id"],
                trigger_id=trigger.id,
                status=EventStatus.CONFIRMED,
                stage=PipelineStage.STAGE_2_SPECIALIST,
                confidence=0.9,
                summary="person",
                captured_at=datetime.now(UTC),
                dedup_key="k",
            )
            session.add(event)
            await session.commit()
            event_id = event.id

        orchestrator = ActionOrchestrator()
        async with session_factory() as session:
            assert await orchestrator.plan_deliveries(session, event_id) == 1
            await session.commit()
        async with session_factory() as session:
            await orchestrator.execute_pending(session, event_id)
            await session.commit()
        async with session_factory() as session:
            delivery = (await session.execute(sa.select(ActionDelivery))).scalar_one()
            assert delivery.status is DeliveryStatus.SENT, delivery.error
        assert len(sender.requests) == 1
        assert sender.requests[0].url == "https://example.com/hook"
