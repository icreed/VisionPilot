"""Regression tests for the phase 5 review fixes: throttles, flag gates, background mail, concurrency.

Each test fails if the fix it covers is reverted. SQLite and fakes only.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime

import pytest
from test_accounts import _enrol, _flags
from test_public_api_compliance import (
    Recorder,
    create_key,
    flags_on,  # noqa: F401
    new_endpoint,
    set_flags,
)
from visionpilot_core.crypto import encrypt_secret
from visionpilot_core.devices.adapters import HttpRequest, HttpResponse
from visionpilot_core.enums import AlertSeverity, CameraAlertKind, SourceKind, SourceStatus

from app.config import get_settings
from app.models import CameraAlert, CameraSource
from app.services import totp, webhooks
from app.services.email import FakeEmailSender, OutboundEmail

# ------------------------------------------------------------------ 2FA throttle (issue 3)


class TestTwoFactorThrottle:
    @pytest.fixture(autouse=True)
    async def _on(self, client, session_factory) -> None:  # noqa: ANN001
        await _flags(client, session_factory, ["feature.two_factor"])

    async def test_confirm_blocks_after_five_wrong_codes(self, client, seeded, auth) -> None:  # noqa: ANN001
        headers = await auth(seeded["member_email"])
        started = await client.post("/api/auth/2fa/enrol", headers=headers)
        secret = started.json()["secret"]
        for _ in range(5):
            bad = await client.post(
                "/api/auth/2fa/confirm", headers=headers, json={"code": "000000"}
            )
            assert bad.status_code == 400
        blocked = await client.post(
            "/api/auth/2fa/confirm", headers=headers, json={"code": totp.code_at(secret)}
        )
        assert blocked.status_code == 429
        assert int(blocked.headers["Retry-After"]) > 0

    async def test_recovery_code_regeneration_blocks(self, client, seeded, auth) -> None:  # noqa: ANN001
        headers = await auth(seeded["member_email"])
        secret, _ = await _enrol(client, headers)
        for _ in range(5):
            bad = await client.post(
                "/api/auth/2fa/recovery-codes", headers=headers, json={"code": "000000"}
            )
            assert bad.status_code == 400
        later = totp.code_at(secret, at=datetime.now(UTC).timestamp() + 30)
        blocked = await client.post(
            "/api/auth/2fa/recovery-codes", headers=headers, json={"code": later}
        )
        assert blocked.status_code == 429

    async def test_disable_blocks_even_with_correct_credentials(self, client, seeded, auth) -> None:  # noqa: ANN001
        headers = await auth(seeded["member_email"])
        secret, codes = await _enrol(client, headers)
        for _ in range(5):
            bad = await client.post(
                "/api/auth/2fa/disable",
                headers=headers,
                json={"password": seeded["password"], "code": "000000"},
            )
            assert bad.status_code == 403
        blocked = await client.post(
            "/api/auth/2fa/disable",
            headers=headers,
            json={"password": seeded["password"], "recoveryCode": codes[0]},
        )
        assert blocked.status_code == 429


# ------------------------------------------------------------------ deletion needs 2FA (issue 4)


class TestDeletionSecondFactor:
    @pytest.fixture(autouse=True)
    async def _on(self, client, session_factory) -> None:  # noqa: ANN001
        await set_flags(client, session_factory, ["feature.tenant_deletion"])
        await _flags(client, session_factory, ["feature.two_factor"])

    async def _schedule(self, client, headers, **extra):  # noqa: ANN001, ANN202
        body = {"confirm": "demo", "password": "correct-horse", **extra}
        return await client.post("/api/compliance/deletion", json=body, headers=headers)

    async def test_code_required_when_owner_has_two_factor(self, client, seeded, auth) -> None:  # noqa: ANN001
        headers = await auth(seeded["owner_email"])
        secret, _ = await _enrol(client, headers)
        assert (await self._schedule(client, headers)).status_code == 403
        assert (await self._schedule(client, headers, code="000000")).status_code == 403
        later = totp.code_at(secret, at=datetime.now(UTC).timestamp() + 30)
        done = await self._schedule(client, headers, code=later)
        assert done.status_code == 202 and done.json()["status"] == "scheduled"

    async def test_recovery_code_is_accepted(self, client, seeded, auth) -> None:  # noqa: ANN001
        headers = await auth(seeded["owner_email"])
        _, codes = await _enrol(client, headers)
        done = await self._schedule(client, headers, recoveryCode=codes[0])
        assert done.status_code == 202

    async def test_owner_without_two_factor_needs_no_code(
        self, client, seeded, auth, session_factory
    ) -> None:  # noqa: ANN001
        # With the two-factor flag on, admin roles must enrol before most routes open.
        await _flags(client, session_factory, ["feature.two_factor"], on=False)
        headers = await auth(seeded["owner_email"])
        assert (await self._schedule(client, headers)).status_code == 202


# ------------------------------------------------------------------ reset mail in background (issue 5)


async def _raw_post(app, path: str, payload: dict, on_response_done) -> int:  # noqa: ANN001
    """Drive the ASGI app directly so the moment the response finishes can be observed."""
    body = json.dumps(payload).encode()
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [
            (b"host", b"test"),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
        ],
        "client": ("127.0.0.1", 1234),
        "server": ("test", 80),
    }
    sent = False
    status_code = 0

    async def receive() -> dict:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        await asyncio.sleep(3600)
        return {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = message["status"]
        elif message["type"] == "http.response.body" and not message.get("more_body"):
            on_response_done()

    await app(scope, receive, send)
    return status_code


class SlowMailbox(FakeEmailSender):
    """Records whether the response had already finished when the send started."""

    def __init__(self) -> None:
        super().__init__()
        self.response_done = False
        self.started_after_response: list[bool] = []

    async def send(self, message: OutboundEmail) -> None:
        self.started_after_response.append(self.response_done)
        await asyncio.sleep(0.05)
        await super().send(message)


class TestPasswordResetBackground:
    async def test_known_address_sends_after_the_response(
        self, client, seeded, session_factory
    ) -> None:  # noqa: ANN001
        await _flags(client, session_factory, ["feature.password_reset"])
        box = SlowMailbox()
        client._app.state.email_sender = box  # type: ignore[attr-defined]

        def done() -> None:
            box.response_done = True

        code = await _raw_post(
            client._app,  # type: ignore[attr-defined]
            "/api/auth/password-reset/request",
            {"email": seeded["member_email"]},
            done,
        )
        assert code == 200
        assert box.started_after_response == [True]
        assert len(box.sent) == 1

    async def test_unknown_address_answers_identically(
        self, client, seeded, session_factory
    ) -> None:  # noqa: ANN001
        await _flags(client, session_factory, ["feature.password_reset"])
        box = FakeEmailSender()
        client._app.state.email_sender = box  # type: ignore[attr-defined]
        known = await client.post(
            "/api/auth/password-reset/request", json={"email": seeded["member_email"]}
        )
        unknown = await client.post(
            "/api/auth/password-reset/request", json={"email": "nobody@nowhere.test"}
        )
        assert known.status_code == unknown.status_code == 200
        assert known.json() == unknown.json()
        assert [m.to for m in box.sent] == [seeded["member_email"]]


# ------------------------------------------------------------------ public API auth throttle (issue 7 area)


class TestPublicAuthThrottle:
    async def test_bad_keys_block_the_ip_not_others(
        self, client, seeded, auth, session_factory, monkeypatch
    ) -> None:  # noqa: ANN001
        await set_flags(client, session_factory, ["feature.public_api"])
        monkeypatch.setattr(get_settings(), "TRUSTED_PROXIES", ["127.0.0.1/32"])
        headers = await auth(seeded["owner_email"])
        key = (await create_key(client, headers))["key"]
        attacker = {"Authorization": "Bearer vp_live_wrong", "X-Forwarded-For": "203.0.113.9"}
        for _ in range(30):
            r = await client.get("/api/public/v1/events", headers=attacker)
            assert r.status_code == 401
        assert (await client.get("/api/public/v1/events", headers=attacker)).status_code == 429
        # Even the right key from the blocked address waits.
        same_ip = {"Authorization": f"Bearer {key}", "X-Forwarded-For": "203.0.113.9"}
        assert (await client.get("/api/public/v1/events", headers=same_ip)).status_code == 429
        other_ip = {"Authorization": f"Bearer {key}", "X-Forwarded-For": "198.51.100.7"}
        assert (await client.get("/api/public/v1/events", headers=other_ip)).status_code == 200


# ------------------------------------------------------------------ flag gates (issues 10, 11, 12)


class TestFlagGates:
    async def test_admin_compliance_routes_follow_deletion_flag(
        self, client, seeded, auth, session_factory
    ) -> None:  # noqa: ANN001
        staff = await auth(seeded["staff_email"])
        for path in ("/api/admin/compliance/legal-holds", "/api/admin/compliance/deletions"):
            assert (await client.get(path, headers=staff)).status_code == 404
        await set_flags(client, session_factory, ["feature.tenant_deletion"])
        for path in ("/api/admin/compliance/legal-holds", "/api/admin/compliance/deletions"):
            assert (await client.get(path, headers=staff)).status_code == 200

    async def test_consent_acknowledgement_follows_flag(
        self, client, seeded, auth, session_factory
    ) -> None:  # noqa: ANN001
        owner = await auth(seeded["owner_email"])
        url = "/api/compliance/consent-acknowledgement"
        await set_flags(client, session_factory, ["feature.consent_notices"], on=False)
        assert (await client.post(url, headers=owner)).status_code == 404
        await set_flags(client, session_factory, ["feature.consent_notices"])
        assert (await client.post(url, headers=owner)).status_code == 204

    async def test_camera_alerts_show_only_kinds_of_enabled_flags(
        self, client, seeded, auth, session_factory
    ) -> None:  # noqa: ANN001
        owner = await auth(seeded["owner_email"])
        async with session_factory() as session:
            for kind in (
                CameraAlertKind.OFFLINE,
                CameraAlertKind.RECOVERED,
                CameraAlertKind.BLOCKED_LENS,
                CameraAlertKind.MOVED,
                CameraAlertKind.TAMPER_CLEARED,
            ):
                session.add(
                    CameraAlert(
                        org_id=seeded["org_id"],
                        source_id=seeded["source_id"],
                        kind=kind,
                        severity=AlertSeverity.WARNING,
                        summary=kind.value,
                        detail={},
                    )
                )
            await session.commit()

        async def kinds() -> set[str]:
            body = (await client.get("/api/camera-alerts", headers=owner)).json()
            return {i["kind"] for i in body["items"]}

        await set_flags(client, session_factory, ["feature.camera_offline_alerts"])
        assert await kinds() == {"OFFLINE", "RECOVERED"}
        await set_flags(client, session_factory, ["feature.camera_offline_alerts"], on=False)
        await set_flags(client, session_factory, ["feature.tamper_alerts"])
        assert await kinds() == {"BLOCKED_LENS", "MOVED", "TAMPER_CLEARED"}

    async def test_test_connection_of_saved_hls_source_needs_http_flag(
        self, client, seeded, auth, session_factory
    ) -> None:  # noqa: ANN001
        owner = await auth(seeded["owner_email"])
        await set_flags(client, session_factory, ["feature.connection_test"])
        url = "https://93.184.216.34/live/index.m3u8"
        async with session_factory() as session:
            source = CameraSource(
                org_id=seeded["org_id"],
                name="Lobby HLS",
                kind=SourceKind.HLS,
                status=SourceStatus.PENDING,
                encrypted_url=encrypt_secret(url, get_settings().CREDENTIAL_ENCRYPTION_KEY),
                redacted_url=url,
            )
            session.add(source)
            await session.commit()
            source_id = source.id
        response = await client.post(
            "/api/sources/test-connection", headers=owner, json={"sourceId": source_id}
        )
        assert response.status_code == 404


# ------------------------------------------------------------------ concurrent webhooks (issue 7)


@pytest.mark.usefixtures("flags_on")
class TestWebhookConcurrency:
    async def test_slow_endpoint_does_not_delay_another(
        self, client, seeded, auth, session_factory, monkeypatch
    ) -> None:  # noqa: ANN001
        headers = await auth(seeded["owner_email"])
        await new_endpoint(
            client, headers, url="https://slow.example.com/in", monkeypatch=monkeypatch
        )
        await new_endpoint(
            client, headers, url="https://fast.example.com/in", monkeypatch=monkeypatch
        )
        async with session_factory() as session:
            assert await webhooks.enqueue(session, seeded["org_id"], "event.created", {"e": 1}) == 2
            await session.commit()

        finished: dict[str, float] = {}
        recorder = Recorder()

        async def sender(request: HttpRequest, **kwargs) -> HttpResponse:  # noqa: ANN003
            if "slow" in request.url:
                await asyncio.sleep(0.4)
            finished[request.url] = time.monotonic()
            return await recorder(request, **kwargs)

        began = time.monotonic()
        assert await webhooks.deliver_due(sender) == 2
        total = time.monotonic() - began
        fast = finished["https://fast.example.com/in"] - began
        assert fast < 0.3, "the fast endpoint waited for the slow one"
        assert total < 0.75
