"""Public API keys, outbound webhooks, rate limits, export, deletion, retention, legal hold.

SQLite and fakes only. Webhook sending uses an injected sender; the SSRF guard is exercised with
real literal-IP URLs (no DNS, no network). Export and deletion run against an in-memory storage.
"""

from __future__ import annotations

import json
import zipfile
from datetime import UTC, datetime, timedelta
from io import BytesIO

import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from visionpilot_core.devices.adapters import HttpRequest, HttpResponse
from visionpilot_core.enums import EventStatus, MediaKind, MediaStatus

from app.models import (
    AuditLog,
    CameraSource,
    DataExport,
    DeletionRequest,
    Event,
    EventMedia,
    LegalHold,
    Organization,
    PrivacyMask,
    PublicApiKey,
    Trigger,
    User,
    WebhookDelivery,
    WebhookEndpoint,
)
from app.services import compliance, publicapi, webhooks
from app.services.email import FakeEmailSender
from app.services.flags import ensure_defaults
from app.services.netguard import UnsafeUrl
from app.services.sweeps import Sweeps

ALL_FLAGS = [
    "feature.public_api",
    "feature.outbound_webhooks",
    "feature.public_api_rate_limits",
    "feature.tenant_export",
    "feature.tenant_deletion",
    "feature.retention_settings",
    "feature.privacy_masking",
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


class FakeStorage:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.signed: list[tuple[str, int]] = []
        self.put_file_calls = 0

    async def put_bytes(self, key: str, body: bytes, content_type: str) -> None:
        self.objects[key] = body

    async def put_file(self, key: str, fileobj, content_type: str) -> None:  # noqa: ANN001
        self.put_file_calls += 1
        self.objects[key] = fileobj.read()

    async def get_bytes(self, key: str) -> bytes:
        return self.objects[key]

    async def signed_get_url(self, key: str, ttl_seconds: int = 300) -> str:
        self.signed.append((key, ttl_seconds))
        return f"https://storage.test/{key}?ttl={ttl_seconds}&sig=abc"

    async def delete_objects(self, keys: list[str]) -> int:
        n = 0
        for key in keys:
            if self.objects.pop(key, None) is not None:
                n += 1
        return n


def make_sweeps(storage: FakeStorage) -> Sweeps:
    return Sweeps(None, storage)  # type: ignore[arg-type]


async def make_event(session_factory, seeded, *, age_days: int = 0, media_key: str | None = None):  # noqa: ANN001, ANN201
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
        when = datetime.now(UTC) - timedelta(days=age_days)
        event = Event(
            org_id=seeded["org_id"],
            trigger_id=trigger.id,
            source_id=seeded["source_id"],
            status=EventStatus.CONFIRMED,
            summary="person at gate",
            dedup_key=f"dk_{age_days}_{media_key}",
            confidence=0.9,
            captured_at=when,
            detected_at=when,
        )
        session.add(event)
        await session.flush()
        if media_key:
            session.add(
                EventMedia(
                    event_id=event.id,
                    kind=MediaKind.FRAME,
                    status=MediaStatus.READY,
                    storage_key=media_key,
                    mime_type="image/jpeg",
                    size_bytes=4,
                    expires_at=when + timedelta(days=30),
                    created_at=when,
                )
            )
        await session.commit()
        return event.id


async def create_key(client, headers, scopes=None, **extra):  # noqa: ANN001, ANN201
    response = await client.post(
        "/api/api-keys",
        json={"name": "ci", "scopes": scopes or ["events:read", "cameras:read"], **extra},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()


# ---------------------------------------------------------------- API keys


class TestApiKeys:
    async def test_flag_off_hides_routes(self, client, seeded, auth) -> None:  # noqa: ANN001
        headers = await auth(seeded["owner_email"])
        assert (await client.get("/api/api-keys", headers=headers)).status_code == 404

    async def test_secret_shown_once_and_stored_hashed(
        self,
        client,
        seeded,
        auth,
        flags_on,
        session_factory,  # noqa: ANN001
    ) -> None:
        headers = await auth(seeded["owner_email"])
        created = await create_key(client, headers)
        key = created["key"]
        assert key.startswith("vpk_") and created["keyPrefix"] in key
        listing = (await client.get("/api/api-keys", headers=headers)).json()
        assert listing["nextCursor"] is None
        assert "key" not in listing["items"][0]
        async with session_factory() as session:
            row = (await session.execute(sa.select(PublicApiKey))).scalar_one()
        assert key not in row.key_hash and row.key_hash != key and len(row.key_hash) == 64

    async def test_member_cannot_manage_keys(self, client, seeded, auth, flags_on) -> None:  # noqa: ANN001
        headers = await auth(seeded["member_email"])
        response = await client.post(
            "/api/api-keys", json={"name": "x", "scopes": ["events:read"]}, headers=headers
        )
        assert response.status_code == 403

    async def test_unknown_scope_rejected(self, client, seeded, auth, flags_on) -> None:  # noqa: ANN001
        headers = await auth(seeded["owner_email"])
        response = await client.post(
            "/api/api-keys", json={"name": "x", "scopes": ["admin:all"]}, headers=headers
        )
        assert response.status_code == 422

    async def test_public_auth_scopes_revocation_and_last_used(
        self,
        client,
        seeded,
        auth,
        flags_on,
        session_factory,  # noqa: ANN001
    ) -> None:
        headers = await auth(seeded["owner_email"])
        events_only = await create_key(client, headers, scopes=["events:read"])
        bearer = {"Authorization": f"Bearer {events_only['key']}"}

        assert (await client.get("/api/public/v1/events", headers=bearer)).status_code == 200
        assert (await client.get("/api/public/v1/cameras", headers=bearer)).status_code == 403
        assert (await client.get("/api/public/v1/events")).status_code == 401
        bad = {"Authorization": f"Bearer {events_only['key'][:-3]}xyz"}
        assert (await client.get("/api/public/v1/events", headers=bad)).status_code == 401
        assert (
            await client.get("/api/public/v1/events", headers={"Authorization": "Bearer nope"})
        ).status_code == 401

        async with session_factory() as session:
            row = (await session.execute(sa.select(PublicApiKey))).scalar_one()
            assert row.last_used_at is not None

        revoked = await client.delete(f"/api/api-keys/{events_only['id']}", headers=headers)
        assert revoked.status_code == 200 and revoked.json()["revokedAt"]
        assert (await client.get("/api/public/v1/events", headers=bearer)).status_code == 401

    async def test_public_api_is_org_scoped_and_paginated(
        self,
        client,
        seeded,
        auth,
        flags_on,
        session_factory,  # noqa: ANN001
    ) -> None:
        for age in range(3):
            await make_event(session_factory, seeded, age_days=age)
        headers = await auth(seeded["owner_email"])
        bearer = {"Authorization": f"Bearer {(await create_key(client, headers))['key']}"}
        first = (await client.get("/api/public/v1/events?limit=2", headers=bearer)).json()
        assert len(first["items"]) == 2 and first["nextCursor"]
        second = (
            await client.get(
                f"/api/public/v1/events?limit=2&cursor={first['nextCursor']}", headers=bearer
            )
        ).json()
        assert len(second["items"]) == 1 and second["nextCursor"] is None
        cameras = (await client.get("/api/public/v1/cameras", headers=bearer)).json()
        assert [c["name"] for c in cameras["items"]] == ["Front Gate"]

        # A key of the other org sees none of it.
        other = await auth(seeded["intruder_email"])
        other_bearer = {"Authorization": f"Bearer {(await create_key(client, other))['key']}"}
        assert (await client.get("/api/public/v1/events", headers=other_bearer)).json()[
            "items"
        ] == []
        some_id = first["items"][0]["id"]
        assert (
            await client.get(f"/api/public/v1/events/{some_id}", headers=other_bearer)
        ).status_code == 404

    async def test_docs_and_openapi_are_served(self, client) -> None:  # noqa: ANN001
        docs = await client.get("/api/public/docs")
        assert docs.status_code == 200
        spec = (await client.get("/api/public/openapi.json")).json()
        assert "/v1/events" in spec["paths"]
        assert {t["name"] for t in spec["tags"]} >= {"events", "cameras"}

    async def test_key_format_helpers(self) -> None:
        full, prefix, digest = publicapi.generate_key()
        assert publicapi.parse_prefix(full) == prefix
        assert publicapi.parse_prefix("vpk_zzzzzzzz_secret_value") is None
        assert publicapi.parse_prefix("other") is None
        assert len(digest) == 64


# ---------------------------------------------------------------- rate limits


class TestRateLimits:
    async def test_per_key_limit_returns_429_with_retry_after(
        self,
        client,
        seeded,
        auth,
        flags_on,  # noqa: ANN001
    ) -> None:
        headers = await auth(seeded["owner_email"])
        key = await create_key(client, headers, rateLimitPerMinute=2)
        bearer = {"Authorization": f"Bearer {key['key']}"}
        assert (await client.get("/api/public/v1/me", headers=bearer)).status_code == 200
        assert (await client.get("/api/public/v1/me", headers=bearer)).status_code == 200
        blocked = await client.get("/api/public/v1/me", headers=bearer)
        assert blocked.status_code == 429
        assert int(blocked.headers["retry-after"]) >= 1

    async def test_org_limit_follows_plan_and_is_shared_across_keys(
        self,
        client,
        seeded,
        auth,
        flags_on,
        session_factory,  # noqa: ANN001
    ) -> None:
        from app.models import Plan
        from app.services.quotas import ensure_default_plans

        async with session_factory() as session:
            await ensure_default_plans(session)
            plan = (await session.execute(sa.select(Plan).where(Plan.key == "free"))).scalar_one()
            plan.limits = {**plan.limits, "public_api_rpm": 3}
            await session.commit()
        headers = await auth(seeded["owner_email"])
        a = {"Authorization": f"Bearer {(await create_key(client, headers))['key']}"}
        b = {"Authorization": f"Bearer {(await create_key(client, headers))['key']}"}
        codes = [
            (await client.get("/api/public/v1/me", headers=h)).status_code for h in (a, b, a, b)
        ]
        assert codes == [200, 200, 200, 429]

    async def test_flag_off_means_no_limit(
        self, client, seeded, auth, flags_on, session_factory
    ) -> None:  # noqa: ANN001
        await set_flags(client, session_factory, ["feature.public_api_rate_limits"], on=False)
        headers = await auth(seeded["owner_email"])
        key = await create_key(client, headers, rateLimitPerMinute=1)
        bearer = {"Authorization": f"Bearer {key['key']}"}
        codes = {
            (await client.get("/api/public/v1/me", headers=bearer)).status_code for _ in range(4)
        }
        assert codes == {200}


# ---------------------------------------------------------------- webhooks


class Recorder:
    def __init__(self, statuses: list[int] | None = None) -> None:
        self.requests: list[HttpRequest] = []
        self.statuses = statuses or [200]

    async def __call__(self, request: HttpRequest, **kwargs) -> HttpResponse:  # noqa: ANN003
        self.requests.append(request)
        code = self.statuses[min(len(self.requests) - 1, len(self.statuses) - 1)]
        return HttpResponse(status=code)


async def new_endpoint(client, headers, url="https://hooks.example.com/in", monkeypatch=None):  # noqa: ANN001, ANN201
    async def allow(url: str, **kwargs) -> None:  # noqa: ANN003
        return None

    if monkeypatch is not None:
        monkeypatch.setattr(webhooks, "validate_url", allow)
    response = await client.post(
        "/api/webhook-endpoints", json={"url": url, "eventTypes": ["*"]}, headers=headers
    )
    return response


class TestWebhooks:
    async def test_signature_covers_timestamp_and_body(self) -> None:
        secret = "whsec_abc"
        body = b'{"a":1}'
        header = webhooks.signature_header([secret], 1_700_000_000, body)
        assert webhooks.verify_signature(secret, header, body, now=1_700_000_100)
        assert not webhooks.verify_signature(secret, header, b'{"a":2}', now=1_700_000_100)
        assert not webhooks.verify_signature("whsec_other", header, body, now=1_700_000_100)
        # Replayed outside the tolerance window.
        assert not webhooks.verify_signature(secret, header, body, now=1_700_001_000)
        tampered_ts = header.replace("t=1700000000", "t=1700000050")
        assert not webhooks.verify_signature(secret, tampered_ts, body, now=1_700_000_100)

    async def test_ssrf_guard_on_create(self, client, seeded, auth, flags_on) -> None:  # noqa: ANN001
        headers = await auth(seeded["owner_email"])
        for url in (
            "https://127.0.0.1/hook",
            "https://169.254.169.254/latest/meta-data",
            "https://10.0.0.5/x",
            "http://hooks.example.com/x",
            "https://user:pw@8.8.8.8/x",
        ):
            response = await client.post(
                "/api/webhook-endpoints", json={"url": url, "eventTypes": ["*"]}, headers=headers
            )
            assert response.status_code == 422, url
        with pytest.raises(UnsafeUrl):
            await webhooks.validate_url("https://localhost/x", resolver=_loopback)

    async def test_ssrf_guard_on_send(self, client, seeded, session_factory) -> None:  # noqa: ANN001
        """A row pointing at an internal address (for example after DNS changes) is never sent."""
        async with session_factory() as session:
            endpoint = WebhookEndpoint(
                org_id=seeded["org_id"],
                url="https://127.0.0.1/hook",
                event_types=["*"],
                secret_encrypted=webhooks.seal("whsec_x"),
            )
            session.add(endpoint)
            await session.flush()
            await webhooks.enqueue_one(session, endpoint, "webhook.test", {})
            await session.commit()
        assert await webhooks.deliver_due(webhooks.https_sender) == 1
        async with session_factory() as session:
            delivery = (await session.execute(sa.select(WebhookDelivery))).scalar_one()
        assert delivery.status == "failed" and "blocked target" in (delivery.last_error or "")

    async def test_create_shows_secret_once_and_lists_without_it(
        self,
        client,
        seeded,
        auth,
        flags_on,
        monkeypatch,  # noqa: ANN001
    ) -> None:
        headers = await auth(seeded["owner_email"])
        created = (await new_endpoint(client, headers, monkeypatch=monkeypatch)).json()
        assert created["secret"].startswith("whsec_")
        listing = (await client.get("/api/webhook-endpoints", headers=headers)).json()
        assert "secret" not in listing["items"][0] and listing["nextCursor"] is None

    async def test_delivery_signs_and_logs(
        self,
        client,
        seeded,
        auth,
        flags_on,
        session_factory,
        monkeypatch,  # noqa: ANN001
    ) -> None:
        headers = await auth(seeded["owner_email"])
        created = (await new_endpoint(client, headers, monkeypatch=monkeypatch)).json()
        async with session_factory() as session:
            assert (
                await webhooks.enqueue(
                    session, seeded["org_id"], "event.created", {"eventId": "e1"}
                )
                == 1
            )
            await session.commit()
        sender = Recorder()
        assert await webhooks.deliver_due(sender) == 1
        request = sender.requests[0]
        assert request.url == "https://hooks.example.com/in"
        assert request.body is not None
        assert webhooks.verify_signature(
            created["secret"], request.headers[webhooks.SIGNATURE_HEADER], request.body
        )
        assert json.loads(request.body)["data"] == {"eventId": "e1"}
        log = (
            await client.get(f"/api/webhook-endpoints/{created['id']}/deliveries", headers=headers)
        ).json()
        assert log["items"][0]["status"] == "delivered" and log["items"][0]["attempts"] == 1
        # A second sweep does not resend.
        assert await webhooks.deliver_due(sender) == 0

    async def test_retries_with_backoff_then_gives_up(
        self,
        client,
        seeded,
        auth,
        flags_on,
        session_factory,
        monkeypatch,  # noqa: ANN001
    ) -> None:
        headers = await auth(seeded["owner_email"])
        await new_endpoint(client, headers, monkeypatch=monkeypatch)
        async with session_factory() as session:
            await webhooks.enqueue(session, seeded["org_id"], "event.created", {})
            await session.commit()
        sender = Recorder([500])
        clock = datetime.now(UTC)
        waits = []
        for attempt in range(1, 7):
            assert await webhooks.deliver_due(sender, now=clock) == 1
            async with session_factory() as session:
                d = (await session.execute(sa.select(WebhookDelivery))).scalar_one()
            assert d.attempts == attempt
            if d.status == "failed":
                break
            nxt = d.next_attempt_at.replace(tzinfo=UTC)
            waits.append(int((nxt - clock).total_seconds()))
            # Not due yet: nothing happens until the backoff has passed.
            assert await webhooks.deliver_due(sender, now=clock) == 0
            clock = nxt
        assert waits == [30, 120, 600, 3600, 21600]
        assert d.status == "failed" and d.attempts == 6
        assert d.last_status_code == 500

    async def test_two_replicas_cannot_send_the_same_row(
        self,
        client,
        seeded,
        auth,
        flags_on,
        session_factory,
        monkeypatch,  # noqa: ANN001
    ) -> None:
        headers = await auth(seeded["owner_email"])
        await new_endpoint(client, headers, monkeypatch=monkeypatch)
        async with session_factory() as session:
            await webhooks.enqueue(session, seeded["org_id"], "event.created", {})
            await session.commit()
        sender = Recorder()
        # Simulate another replica having claimed the row: its lease pushes next_attempt_at out.
        async with session_factory() as session:
            await session.execute(
                sa.update(WebhookDelivery).values(
                    next_attempt_at=datetime.now(UTC) + timedelta(seconds=90)
                )
            )
            await session.commit()
        assert await webhooks.deliver_due(sender) == 0 and sender.requests == []

    async def test_rotation_signs_with_both_secrets_during_overlap(
        self,
        client,
        seeded,
        auth,
        flags_on,
        session_factory,
        monkeypatch,  # noqa: ANN001
    ) -> None:
        headers = await auth(seeded["owner_email"])
        created = (await new_endpoint(client, headers, monkeypatch=monkeypatch)).json()
        rotated = (
            await client.post(
                f"/api/webhook-endpoints/{created['id']}/rotate-secret", headers=headers
            )
        ).json()
        assert rotated["secret"] != created["secret"]
        async with session_factory() as session:
            await webhooks.enqueue(session, seeded["org_id"], "event.created", {})
            await session.commit()
        sender = Recorder()
        await webhooks.deliver_due(sender)
        request = sender.requests[0]
        header = request.headers[webhooks.SIGNATURE_HEADER]
        assert request.body is not None
        assert webhooks.verify_signature(rotated["secret"], header, request.body)
        assert webhooks.verify_signature(created["secret"], header, request.body)

        # After the overlap only the new secret signs.
        async with session_factory() as session:
            endpoint = (await session.execute(sa.select(WebhookEndpoint))).scalar_one()
            keys = webhooks.signing_secrets(endpoint, datetime.now(UTC) + timedelta(hours=25))
        assert keys == [rotated["secret"]]

    async def test_org_isolation_and_event_filter(
        self,
        client,
        seeded,
        auth,
        flags_on,
        session_factory,
        monkeypatch,  # noqa: ANN001
    ) -> None:
        headers = await auth(seeded["owner_email"])
        other = await auth(seeded["intruder_email"])
        created = (await new_endpoint(client, headers, monkeypatch=monkeypatch)).json()
        assert (
            await client.delete(f"/api/webhook-endpoints/{created['id']}", headers=other)
        ).status_code == 404
        assert (
            await client.get(f"/api/webhook-endpoints/{created['id']}/deliveries", headers=other)
        ).status_code == 404
        await client.patch(
            f"/api/webhook-endpoints/{created['id']}",
            json={"eventTypes": ["webhook.test"]},
            headers=headers,
        )
        async with session_factory() as session:
            assert await webhooks.enqueue(session, seeded["org_id"], "event.created", {}) == 0

    async def test_endpoint_disabled_after_repeated_failures(
        self,
        client,
        seeded,
        auth,
        flags_on,
        session_factory,
        monkeypatch,  # noqa: ANN001
    ) -> None:
        monkeypatch.setenv("WEBHOOK_DISABLE_AFTER_FAILURES", "5")
        from app.config import get_settings

        get_settings.cache_clear()
        try:
            headers = await auth(seeded["owner_email"])
            await new_endpoint(client, headers, monkeypatch=monkeypatch)
            async with session_factory() as session:
                for _ in range(5):
                    await webhooks.enqueue(session, seeded["org_id"], "event.created", {})
                await session.commit()
            # A sweep stops at an endpoint's first failure, so each sweep adds one.
            recorder = Recorder([503])
            for _ in range(5):
                await webhooks.deliver_due(recorder)
            async with session_factory() as session:
                endpoint = (await session.execute(sa.select(WebhookEndpoint))).scalar_one()
            assert endpoint.active is False and endpoint.disabled_reason
        finally:
            get_settings.cache_clear()

    async def test_prune_log_removes_old_finished_rows(
        self, client, seeded, session_factory
    ) -> None:  # noqa: ANN001
        async with session_factory() as session:
            endpoint = WebhookEndpoint(
                org_id=seeded["org_id"],
                url="https://hooks.example.com/x",
                event_types=["*"],
                secret_encrypted=webhooks.seal("whsec_x"),
            )
            session.add(endpoint)
            await session.flush()
            old = datetime.now(UTC) - timedelta(days=40)
            session.add_all(
                [
                    WebhookDelivery(
                        org_id=seeded["org_id"],
                        endpoint_id=endpoint.id,
                        event_type="e",
                        status=state,
                        created_at=old,
                    )
                    for state in ("delivered", "failed", "pending")
                ]
            )
            await session.commit()
        assert await webhooks.prune_log() == 2


async def _loopback(host: str, port: int) -> list[str]:
    return ["127.0.0.1"]


# ---------------------------------------------------------------- retention


class TestRetention:
    async def test_bounded_by_plan(self, client, seeded, auth, flags_on) -> None:  # noqa: ANN001
        headers = await auth(seeded["owner_email"])
        current = (await client.get("/api/compliance/retention", headers=headers)).json()
        assert current["mediaMaxDays"] == 7  # free plan default
        too_long = await client.put(
            "/api/compliance/retention", json={"mediaDays": 30}, headers=headers
        )
        assert too_long.status_code == 422 and "7" in too_long.json()["detail"]
        ok = await client.put(
            "/api/compliance/retention", json={"mediaDays": 5, "eventDays": 20}, headers=headers
        )
        assert ok.status_code == 200 and ok.json()["mediaDays"] == 5
        assert (
            await client.put("/api/compliance/retention", json={"mediaDays": 0}, headers=headers)
        ).status_code == 422

    async def test_camera_override_and_pagination(
        self,
        client,
        seeded,
        auth,
        flags_on,
        session_factory,  # noqa: ANN001
    ) -> None:
        headers = await auth(seeded["owner_email"])
        source = seeded["source_id"]
        assert (
            await client.put(
                f"/api/compliance/retention/cameras/{source}", json={"days": 99}, headers=headers
            )
        ).status_code == 422
        ok = await client.put(
            f"/api/compliance/retention/cameras/{source}", json={"days": 2}, headers=headers
        )
        assert ok.json()["effectiveDays"] == 2
        listing = (await client.get("/api/compliance/retention/cameras", headers=headers)).json()
        assert listing["items"][0]["retentionDays"] == 2 and listing["nextCursor"] is None
        async with session_factory() as session:
            assert await compliance.media_days_for(session, seeded["org_id"], source) == 2
        cleared = await client.put(
            f"/api/compliance/retention/cameras/{source}", json={"days": None}, headers=headers
        )
        assert cleared.json()["retentionDays"] is None
        other = await auth(seeded["intruder_email"])
        assert (
            await client.put(
                f"/api/compliance/retention/cameras/{source}", json={"days": 1}, headers=other
            )
        ).status_code == 404

    async def test_lowering_retention_shortens_existing_media_and_reaper_enforces(
        self,
        client,
        seeded,
        auth,
        flags_on,
        session_factory,  # noqa: ANN001
    ) -> None:
        old_id = await make_event(session_factory, seeded, age_days=4, media_key="o/old.jpg")
        new_id = await make_event(session_factory, seeded, age_days=0, media_key="o/new.jpg")
        headers = await auth(seeded["owner_email"])
        response = await client.put(
            "/api/compliance/retention", json={"mediaDays": 3}, headers=headers
        )
        assert response.status_code == 200
        storage = FakeStorage()
        storage.objects = {"o/old.jpg": b"x", "o/new.jpg": b"y"}
        await make_sweeps(storage).reap_expired_media()
        assert "o/old.jpg" not in storage.objects and "o/new.jpg" in storage.objects
        async with session_factory() as session:
            remaining = set((await session.execute(sa.select(EventMedia.event_id))).scalars())
        assert remaining == {new_id} and old_id not in remaining

    async def test_event_reaper_uses_org_retention(
        self,
        client,
        seeded,
        session_factory,  # noqa: ANN001
    ) -> None:
        await make_event(session_factory, seeded, age_days=40, media_key=None)
        keep = await make_event(session_factory, seeded, age_days=1, media_key=None)
        async with session_factory() as session:
            await session.execute(
                sa.update(Organization)
                .where(Organization.id == seeded["org_id"])
                .values(event_retention_days=30)
            )
            await session.commit()
        await make_sweeps(FakeStorage()).reap_expired_events()
        async with session_factory() as session:
            ids = set((await session.execute(sa.select(Event.id))).scalars())
        assert ids == {keep}


# ---------------------------------------------------------------- legal hold


class TestLegalHold:
    async def test_hold_blocks_reapers_until_released(
        self,
        client,
        seeded,
        auth,
        session_factory,  # noqa: ANN001
        flags_on,  # noqa: ANN001
    ) -> None:
        await make_event(session_factory, seeded, age_days=40, media_key="o/held.jpg")
        async with session_factory() as session:
            await session.execute(
                sa.update(Organization)
                .where(Organization.id == seeded["org_id"])
                .values(event_retention_days=30)
            )
            await session.commit()
        staff = await auth(seeded["staff_email"])
        placed = await client.post(
            "/api/admin/compliance/legal-holds",
            json={"orgId": seeded["org_id"], "reason": "litigation 123"},
            headers=staff,
        )
        assert placed.status_code == 201
        storage = FakeStorage()
        storage.objects = {"o/held.jpg": b"x"}
        sweeps = make_sweeps(storage)
        await sweeps.reap_expired_media()
        await sweeps.reap_expired_events()
        async with session_factory() as session:
            assert (
                await session.execute(sa.select(sa.func.count()).select_from(Event))
            ).scalar_one() == 1
        assert "o/held.jpg" in storage.objects

        listing = (
            await client.get("/api/admin/compliance/legal-holds?active=true", headers=staff)
        ).json()
        assert [h["id"] for h in listing["items"]] == [placed.json()["id"]]
        released = await client.delete(
            f"/api/admin/compliance/legal-holds/{placed.json()['id']}", headers=staff
        )
        assert released.json()["releasedAt"]
        await sweeps.reap_expired_media()
        await sweeps.reap_expired_events()
        async with session_factory() as session:
            assert (
                await session.execute(sa.select(sa.func.count()).select_from(Event))
            ).scalar_one() == 0
        assert storage.objects == {}

    async def test_only_platform_staff_manage_holds(self, client, seeded, auth) -> None:  # noqa: ANN001
        headers = await auth(seeded["owner_email"])
        response = await client.post(
            "/api/admin/compliance/legal-holds",
            json={"orgId": seeded["org_id"], "reason": "nope nope"},
            headers=headers,
        )
        assert response.status_code == 403


# ---------------------------------------------------------------- export


class TestExport:
    async def test_export_package_and_signed_link(
        self,
        client,
        seeded,
        auth,
        flags_on,
        session_factory,  # noqa: ANN001
    ) -> None:
        await make_event(session_factory, seeded, media_key="o/frame.jpg")
        storage = FakeStorage()
        storage.objects["o/frame.jpg"] = b"JPEG"
        client._app.state.storage = storage  # type: ignore[attr-defined]
        headers = await auth(seeded["owner_email"])

        created = await client.post("/api/compliance/exports", headers=headers)
        assert created.status_code == 202 and created.json()["status"] == "pending"
        assert (await client.post("/api/compliance/exports", headers=headers)).status_code == 409
        # Not ready yet.
        export_id = created.json()["id"]
        link = await client.post(
            f"/api/compliance/exports/{export_id}/download-link", headers=headers
        )
        assert link.status_code == 409

        assert await compliance.process_exports(storage) == 1
        listing = (await client.get("/api/compliance/exports", headers=headers)).json()
        item = listing["items"][0]
        assert item["status"] == "ready" and item["counts"]["events"] == 1
        link = await client.post(
            f"/api/compliance/exports/{export_id}/download-link", headers=headers
        )
        assert link.status_code == 200
        assert "sig=" in link.json()["url"] and storage.signed[-1][1] == 900

        key = next(k for k in storage.objects if k.endswith(".zip"))
        assert key.startswith(seeded["org_id"])
        with zipfile.ZipFile(BytesIO(storage.objects[key])) as archive:
            names = set(archive.namelist())
            assert {"config.json", "events.jsonl", "media_manifest.json"} <= names
            config = json.loads(archive.read("config.json"))
            raw = archive.read("config.json").decode()
            events = [json.loads(line) for line in archive.read("events.jsonl").splitlines()]
            manifest = json.loads(archive.read("media_manifest.json"))
            media_files = [n for n in names if n.startswith("media/")]
        assert events[0]["summary"] == "person at gate"
        assert manifest[0]["included"] is True and len(media_files) == 1
        assert {u["email"] for u in config["users"]} >= {"owner@demo.test"}
        # Credentials never leave: no password hashes, no encrypted camera URL.
        assert "password_hash" not in raw and "encrypted_url" not in raw and "$2b$" not in raw
        assert config["cameras"][0]["name"] == "Front Gate"

    async def test_archive_is_streamed_never_passed_as_bytes(
        self, client, seeded, session_factory
    ) -> None:  # noqa: ANN001
        class StreamOnly(FakeStorage):
            def __init__(self) -> None:
                super().__init__()
                self.chunks: list[int] = []

            async def put_bytes(self, key: str, body: bytes, content_type: str) -> None:
                raise AssertionError("the archive must not be passed as one bytes object")

            async def put_file(self, key: str, fileobj, content_type: str) -> None:  # noqa: ANN001
                self.put_file_calls += 1
                parts = []
                while chunk := fileobj.read(4096):
                    self.chunks.append(len(chunk))
                    parts.append(chunk)
                self.objects[key] = b"".join(parts)

        await make_event(session_factory, seeded, media_key="o/frame.jpg")
        storage = StreamOnly()
        storage.objects["o/frame.jpg"] = b"JPEG" * 5000
        async with session_factory() as session:
            export = await compliance.create_export(session, seeded["org_id"], None)
            await session.commit()
            export_id = export.id
        await compliance.run_export(export_id, storage)
        async with session_factory() as session:
            row = await session.get(DataExport, export_id)
        assert row is not None and row.status == "ready", row and row.error
        assert storage.put_file_calls == 1 and max(storage.chunks) <= 4096
        assert row.size_bytes == sum(storage.chunks)

    async def test_export_is_org_scoped(
        self, client, seeded, auth, flags_on, session_factory
    ) -> None:  # noqa: ANN001
        await make_event(session_factory, seeded)
        storage = FakeStorage()
        client._app.state.storage = storage  # type: ignore[attr-defined]
        owner = await auth(seeded["owner_email"])
        other = await auth(seeded["intruder_email"])
        export_id = (await client.post("/api/compliance/exports", headers=owner)).json()["id"]
        await compliance.process_exports(storage)
        assert (await client.get("/api/compliance/exports", headers=other)).json()["items"] == []
        assert (
            await client.post(f"/api/compliance/exports/{export_id}/download-link", headers=other)
        ).status_code == 404

    async def test_media_over_budget_is_listed_not_copied(
        self,
        client,
        seeded,
        auth,
        flags_on,
        session_factory,
        monkeypatch,  # noqa: ANN001
    ) -> None:
        from app.config import get_settings

        monkeypatch.setenv("EXPORT_MAX_MEDIA_BYTES", "0")
        get_settings.cache_clear()
        try:
            await make_event(session_factory, seeded, media_key="o/big.jpg")
            storage = FakeStorage()
            storage.objects["o/big.jpg"] = b"JPEGJPEG"
            async with session_factory() as session:
                export = await compliance.create_export(session, seeded["org_id"], None)
                await session.commit()
                export_id = export.id
            await compliance.run_export(export_id, storage)
            key = next(k for k in storage.objects if k.endswith(".zip"))
            with zipfile.ZipFile(BytesIO(storage.objects[key])) as archive:
                manifest = json.loads(archive.read("media_manifest.json"))
            assert manifest[0]["included"] is False
        finally:
            get_settings.cache_clear()

    async def test_expired_packages_are_deleted(self, client, seeded, session_factory) -> None:  # noqa: ANN001
        storage = FakeStorage()
        storage.objects["x/exports/e.zip"] = b"zip"
        async with session_factory() as session:
            session.add(
                DataExport(
                    org_id=seeded["org_id"],
                    status="ready",
                    storage_key="x/exports/e.zip",
                    expires_at=datetime.now(UTC) - timedelta(hours=1),
                )
            )
            await session.commit()
        assert await compliance.expire_exports(storage) == 1
        assert storage.objects == {}

    async def test_failed_export_is_recorded(self, client, seeded, session_factory) -> None:  # noqa: ANN001
        class Broken(FakeStorage):
            async def put_file(self, key: str, fileobj, content_type: str) -> None:  # noqa: ANN001
                raise RuntimeError("disk full")

        async with session_factory() as session:
            export = await compliance.create_export(session, seeded["org_id"], None)
            await session.commit()
            export_id = export.id
        await compliance.run_export(export_id, Broken())
        async with session_factory() as session:
            row = await session.get(DataExport, export_id)
        assert row is not None and row.status == "failed" and "disk full" not in (row.error or "")


# ---------------------------------------------------------------- deletion


class TestDeletion:
    async def schedule(self, client, headers, **overrides):  # noqa: ANN001, ANN201
        body = {"confirm": "demo", "password": "correct-horse", **overrides}
        return await client.post("/api/compliance/deletion", json=body, headers=headers)

    async def test_owner_only_and_confirmation_required(
        self, client, seeded, auth, flags_on
    ) -> None:  # noqa: ANN001
        member = await auth(seeded["member_email"])
        assert (await self.schedule(client, member)).status_code == 403
        owner = await auth(seeded["owner_email"])
        assert (await self.schedule(client, owner, password="wrong")).status_code == 403
        assert (await self.schedule(client, owner, confirm="other")).status_code == 403
        done = await self.schedule(client, owner)
        assert done.status_code == 202 and done.json()["status"] == "scheduled"
        assert (await self.schedule(client, owner)).status_code == 409

    async def test_cancel_during_grace(
        self, client, seeded, auth, flags_on, session_factory
    ) -> None:  # noqa: ANN001
        owner = await auth(seeded["owner_email"])
        await self.schedule(client, owner)
        assert (await client.delete("/api/compliance/deletion", headers=owner)).json()[
            "status"
        ] == "none"
        assert (
            await compliance.process_deletions(
                FakeStorage(), now=datetime.now(UTC) + timedelta(days=60)
            )
            == 0
        )

    async def test_grace_period_then_hard_delete_with_receipt_and_tombstone(
        self,
        client,
        seeded,
        auth,
        flags_on,
        session_factory,  # noqa: ANN001
    ) -> None:
        await make_event(session_factory, seeded, media_key="o/a.jpg")
        await make_event(session_factory, seeded, age_days=1, media_key="o/b.jpg")
        storage = FakeStorage()
        storage.objects = {"o/a.jpg": b"1", "o/b.jpg": b"2", "keep/other.jpg": b"3"}
        owner = await auth(seeded["owner_email"])
        scheduled = (await self.schedule(client, owner)).json()
        assert scheduled["graceDays"] == 14

        email = FakeEmailSender()
        # Inside the grace period nothing is deleted.
        assert await compliance.process_deletions(storage, email) == 0
        async with session_factory() as session:
            assert await session.get(Organization, seeded["org_id"]) is not None

        later = datetime.now(UTC) + timedelta(days=15)
        assert await compliance.process_deletions(storage, email, now=later) == 1

        async with session_factory() as session:
            assert await session.get(Organization, seeded["org_id"]) is None
            for model in (Event, CameraSource, EventMedia, User.__mapper__.class_):
                rows = (await session.execute(sa.select(model))).scalars().all()
                assert all(getattr(r, "org_id", None) != seeded["org_id"] for r in rows)
            # The other tenant is untouched.
            assert await session.get(Organization, seeded["other_org_id"]) is not None
            request = (await session.execute(sa.select(DeletionRequest))).scalar_one()
            assert request.status == "completed"
            assert request.receipt["objectsDeleted"] == 2
            assert request.receipt["rowsDeleted"]["events"] == 2
            audit_rows = (await session.execute(sa.select(AuditLog))).scalars().all()
        assert storage.objects == {"keep/other.jpg": b"3"}
        # Only the tombstone survives, with no actor, IP or address.
        tombstones = [a for a in audit_rows if a.org_id is None and a.action == "tenant.deleted"]
        assert len(tombstones) == 1
        t = tombstones[0]
        assert t.actor_id is None and t.ip is None and t.user_agent is None
        assert set(t.metadata_json) == {"receiptId"}
        assert not [a for a in audit_rows if a.org_id == seeded["org_id"]]
        assert "@" not in json.dumps(request.receipt)
        assert email.sent and "Receipt" in email.sent[0].text

    async def test_legal_hold_blocks_deletion(
        self,
        client,
        seeded,
        auth,
        flags_on,
        session_factory,  # noqa: ANN001
    ) -> None:
        owner = await auth(seeded["owner_email"])
        await self.schedule(client, owner)
        async with session_factory() as session:
            session.add(LegalHold(org_id=seeded["org_id"], reason="investigation"))
            await session.commit()
        later = datetime.now(UTC) + timedelta(days=15)
        assert await compliance.process_deletions(FakeStorage(), now=later) == 0
        status = (await client.get("/api/compliance/deletion", headers=owner)).json()
        assert status["status"] == "scheduled" and status["onHold"] is True
        async with session_factory() as session:
            assert await session.get(Organization, seeded["org_id"]) is not None
            await session.execute(sa.update(LegalHold).values(released_at=datetime.now(UTC)))
            await session.commit()
        assert await compliance.process_deletions(FakeStorage(), now=later) == 1

    async def test_object_store_failure_keeps_rows_and_retries(
        self,
        client,
        seeded,
        auth,
        flags_on,
        session_factory,  # noqa: ANN001
    ) -> None:
        await make_event(session_factory, seeded, media_key="o/a.jpg")

        class Flaky(FakeStorage):
            async def delete_objects(self, keys: list[str]) -> int:
                return 0

        owner = await auth(seeded["owner_email"])
        await self.schedule(client, owner)
        later = datetime.now(UTC) + timedelta(days=15)
        assert await compliance.process_deletions(Flaky(), now=later) == 0
        async with session_factory() as session:
            assert await session.get(Organization, seeded["org_id"]) is not None
            request = (await session.execute(sa.select(DeletionRequest))).scalar_one()
            assert request.status == "scheduled"
        storage = FakeStorage()
        storage.objects["o/a.jpg"] = b"x"
        assert await compliance.process_deletions(storage, now=later) == 1

    async def test_platform_receipts_listing_is_paginated(
        self,
        client,
        seeded,
        auth,
        flags_on,
        session_factory,  # noqa: ANN001
    ) -> None:
        owner = await auth(seeded["owner_email"])
        staff = await auth(seeded["staff_email"])
        await self.schedule(client, owner)
        listing = (
            await client.get("/api/admin/compliance/deletions?status=scheduled", headers=staff)
        ).json()
        assert len(listing["items"]) == 1 and listing["nextCursor"] is None


# ---------------------------------------------------------------- masks and notices


class TestMasksAndNotices:
    SQUARE = [
        {"x": 0.1, "y": 0.1},
        {"x": 0.4, "y": 0.1},
        {"x": 0.4, "y": 0.4},
        {"x": 0.1, "y": 0.4},
    ]

    async def test_mask_editor_api(self, client, seeded, auth, flags_on, session_factory) -> None:  # noqa: ANN001
        owner = await auth(seeded["owner_email"])
        base = f"/api/sources/{seeded['source_id']}/masks"
        saved = await client.put(
            base, json={"masks": [{"mode": "blur", "polygon": self.SQUARE}]}, headers=owner
        )
        assert saved.status_code == 200 and saved.json()["items"][0]["mode"] == "blur"
        assert (await client.get(base, headers=owner)).json()["nextCursor"] is None
        connector = (await client.get(f"{base}/connector-format", headers=owner)).json()
        assert connector == {
            seeded["source_id"]: [[[0.1, 0.1], [0.4, 0.1], [0.4, 0.4], [0.1, 0.4]]]
        }
        bad = await client.put(
            base,
            json={"masks": [{"polygon": [{"x": 2, "y": 0}, {"x": 0, "y": 0}, {"x": 1, "y": 1}]}]},
            headers=owner,
        )
        assert bad.status_code == 422
        other = await auth(seeded["intruder_email"])
        assert (await client.put(base, json={"masks": []}, headers=other)).status_code == 404
        replaced = await client.put(base, json={"masks": []}, headers=owner)
        assert replaced.json()["items"] == []
        async with session_factory() as session:
            assert (await session.execute(sa.select(PrivacyMask))).scalars().all() == []

    async def test_masks_reach_the_ingest_bundle_even_with_flag_off(
        self,
        client,
        seeded,
        session_factory,  # noqa: ANN001
    ) -> None:
        from app.services.trigger_cache import TriggerCache

        async with session_factory() as session:
            session.add(
                PrivacyMask(
                    org_id=seeded["org_id"],
                    source_id=seeded["source_id"],
                    mode="black",
                    polygon=self.SQUARE,
                )
            )
            await session.commit()

        class FakeRedis:
            def __init__(self) -> None:
                self.values: dict[str, str] = {}

            async def set(self, key: str, value: str) -> None:
                self.values[key] = value

            async def sadd(self, *args) -> None:  # noqa: ANN002
                return None

        class FakeBus:
            client = FakeRedis()

        cache = TriggerCache(FakeBus())  # type: ignore[arg-type]
        await cache.publish_source(seeded["source_id"])
        bundle = json.loads(next(iter(FakeBus.client.values.values())))
        assert bundle["masks"][0]["mode"] == "black" and len(bundle["masks"][0]["polygon"]) == 4

    async def test_compliance_status_states_audio_and_faces(self, client, seeded, auth) -> None:  # noqa: ANN001
        member = await auth(seeded["member_email"])
        body = (await client.get("/api/compliance/status", headers=member)).json()
        assert body["audioEnabled"] is False and body["faceRecognition"] is False
        assert body["consentNotices"] is True and "monitored" in body["signageText"]
        owner = await auth(seeded["owner_email"])
        ack = await client.post("/api/compliance/consent-acknowledgement", headers=owner)
        assert ack.status_code == 204
        assert (
            await client.post("/api/compliance/consent-acknowledgement", headers=member)
        ).status_code == 403

    async def test_flags_registered_and_off_by_default(self) -> None:
        from app.services.flags import DEFAULT_FLAGS

        by_key = {f.key: f for f in DEFAULT_FLAGS}
        for key in ALL_FLAGS:
            assert key in by_key and by_key[key].enabled is False
        assert by_key["feature.consent_notices"].enabled is True
