"""WEBHOOK, PUSH and VOICE handlers, the circuit breaker, and Web Push crypto."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from pydantic import ValidationError

from visionpilot_core.actions import (
    HANDLER_LIST,
    ActionContext,
    PushActionHandler,
    PushConfig,
    PushOutcome,
    VoiceActionHandler,
    VoiceConfig,
    WebhookActionHandler,
    WebhookConfig,
    describe_actions,
    set_action_runtime,
)
from visionpilot_core.actions.voice import in_quiet_hours
from visionpilot_core.actions.webhook import CircuitBreaker, sign
from visionpilot_core.devices.adapters import HttpRequest, HttpResponse, UnsafeTarget
from visionpilot_core.enums import ActionType
from visionpilot_core.webpush import (
    VapidKeys,
    b64url_decode,
    b64url_encode,
    build_push_request,
    decrypt_payload,
    encrypt_payload,
    vapid_authorization,
)


def make_ctx(**overrides) -> ActionContext:  # noqa: ANN003
    values: dict[str, Any] = {
        "event_id": "evt_1",
        "org_id": "org_1",
        "trigger_id": "trg_1",
        "trigger_name": "Gate",
        "source_id": "src_1",
        "source_name": "Front Gate",
        "preset_label": "Person detected",
        "summary": "A person at the gate",
        "confidence": 0.91,
        "captured_at": datetime(2026, 9, 23, 12, 0, tzinfo=UTC),
        "event_url": "https://app.test/events/evt_1",
        "timezone": "UTC",
    }
    values.update(overrides)
    return ActionContext(**values)


class FakeRuntime:
    def __init__(self) -> None:
        self.enabled = True
        self.responses: list[HttpResponse | Exception] = [HttpResponse(status=200)]
        self.sent: list[HttpRequest] = []
        self.push_outcome = PushOutcome(sent=1, subscriptions=1)
        self.pushed: list[tuple[str, str, dict]] = []
        self.refusal: str | None = None

    async def feature_enabled(self, org_id: str, flag_key: str) -> bool:
        return self.enabled

    async def http_send(self, request: HttpRequest) -> HttpResponse:
        self.sent.append(request)
        item = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(item, Exception):
            raise item
        return item

    async def push_send(self, org_id: str, target: str, message: dict) -> PushOutcome:
        self.pushed.append((org_id, target, message))
        return self.push_outcome

    async def voice_refusal(self, org_id: str, phone: str, now: datetime) -> str | None:
        return self.refusal


@pytest.fixture
def runtime():  # noqa: ANN201
    fake = FakeRuntime()
    set_action_runtime(fake)
    yield fake
    set_action_runtime(None)


def test_registry_has_all_action_types() -> None:
    registered = {h.type for h in HANDLER_LIST}
    assert registered == set(ActionType)
    assert all(entry["available"] for entry in describe_actions())


# ---------------------------------------------------------------- webhook


def test_webhook_config_rejects_unsafe_urls() -> None:
    for bad in ("http://example.com/hook", "https://u:p@example.com/", "https:///x", "ftp://a.b/c"):
        with pytest.raises(ValidationError):
            WebhookConfig(url=bad)
    assert WebhookConfig(url="https://example.com/hook").url == "https://example.com/hook"


async def test_webhook_signs_and_sets_idempotency_key(runtime: FakeRuntime) -> None:
    handler = WebhookActionHandler(breaker=CircuitBreaker())
    config = WebhookConfig(url="https://example.com/hook", signing_secret="s" * 20)
    target = handler.resolve_targets(config)[0]
    result = await handler.execute(make_ctx(), config, target)
    assert result.ok

    request = runtime.sent[0]
    assert request.method == "POST"
    assert request.body is not None
    timestamp = int(request.headers["X-VisionPilot-Signature"].split(",")[0][2:])
    assert request.headers["X-VisionPilot-Signature"] == sign("s" * 20, timestamp, request.body)
    payload = json.loads(request.body)
    assert payload["event"]["id"] == "evt_1"
    assert payload["id"] == request.headers["Idempotency-Key"]

    await handler.execute(make_ctx(), config, target)
    assert runtime.sent[1].headers["Idempotency-Key"] == request.headers["Idempotency-Key"]


async def test_webhook_status_mapping(runtime: FakeRuntime) -> None:
    handler = WebhookActionHandler(breaker=CircuitBreaker(threshold=100))
    config = WebhookConfig(url="https://example.com/hook")
    for status, retryable in ((500, True), (429, True), (408, True), (400, False), (302, False)):
        runtime.responses = [HttpResponse(status=status)]
        result = await handler.execute(make_ctx(), config, config.url)
        assert not result.ok
        assert result.retryable is retryable, status


async def test_webhook_ssrf_refusal_is_permanent(runtime: FakeRuntime) -> None:
    runtime.responses = [UnsafeTarget("target resolves to a non-public address")]
    handler = WebhookActionHandler(breaker=CircuitBreaker())
    config = WebhookConfig(url="https://internal.example/hook")
    result = await handler.execute(make_ctx(), config, config.url)
    assert not result.ok and result.retryable is False


async def test_webhook_network_error_is_retryable(runtime: FakeRuntime) -> None:
    runtime.responses = [TimeoutError("slow")]
    handler = WebhookActionHandler(breaker=CircuitBreaker())
    config = WebhookConfig(url="https://example.com/hook")
    result = await handler.execute(make_ctx(), config, config.url)
    assert not result.ok and result.retryable is True


async def test_webhook_circuit_opens_then_probes(runtime: FakeRuntime) -> None:
    now = [0.0]
    breaker = CircuitBreaker(threshold=3, base_open=30, clock=lambda: now[0])
    handler = WebhookActionHandler(breaker=breaker)
    config = WebhookConfig(url="https://example.com/hook")
    runtime.responses = [HttpResponse(status=503)]
    for _ in range(3):
        await handler.execute(make_ctx(), config, config.url)
    assert len(runtime.sent) == 3

    skipped = await handler.execute(make_ctx(), config, config.url)
    assert len(runtime.sent) == 3
    assert skipped.retryable is True and "Circuit open" in (skipped.error or "")

    now[0] = 31.0  # window over: one probe goes out
    await handler.execute(make_ctx(), config, config.url)
    assert len(runtime.sent) == 4
    # The probe failed, so it reopens immediately with a doubled window.
    await handler.execute(make_ctx(), config, config.url)
    assert len(runtime.sent) == 4
    now[0] = 31.0 + 59.0
    await handler.execute(make_ctx(), config, config.url)
    assert len(runtime.sent) == 4
    now[0] = 31.0 + 61.0
    runtime.responses = [HttpResponse(status=200)]
    assert (await handler.execute(make_ctx(), config, config.url)).ok
    assert breaker.allow("example.com")


async def test_webhook_flag_off_and_dry_run(runtime: FakeRuntime) -> None:
    handler = WebhookActionHandler(breaker=CircuitBreaker())
    config = WebhookConfig(url="https://example.com/hook")
    runtime.enabled = False
    off = await handler.execute(make_ctx(), config, config.url)
    assert not off.ok and off.retryable is False
    runtime.enabled = True
    dry = await handler.execute(make_ctx(), config, config.url, dry_run=True)
    assert dry.ok and runtime.sent == []


# ---------------------------------------------------------------- push


def test_push_targets() -> None:
    handler = PushActionHandler()
    assert handler.resolve_targets(PushConfig()) == ["*"]
    assert handler.resolve_targets(PushConfig(user_ids=["b", "a", "a"])) == ["a", "b"]


async def test_push_outcomes(runtime: FakeRuntime) -> None:
    handler = PushActionHandler()
    config = PushConfig()
    ok = await handler.execute(make_ctx(), config, "*")
    assert ok.ok
    assert runtime.pushed[0][2]["url"] == "/events/evt_1"

    runtime.push_outcome = PushOutcome(transient=1, subscriptions=1)
    assert (await handler.execute(make_ctx(), config, "*")).retryable is True
    runtime.push_outcome = PushOutcome(removed=1, subscriptions=1)
    gone = await handler.execute(make_ctx(), config, "*")
    assert not gone.ok and gone.retryable is False
    runtime.push_outcome = PushOutcome()
    none = await handler.execute(make_ctx(), config, "*")
    assert not none.ok and none.retryable is False
    runtime.enabled = False
    assert (await handler.execute(make_ctx(), config, "*")).retryable is False


# ---------------------------------------------------------------- voice


def test_voice_config_validation() -> None:
    with pytest.raises(ValidationError):
        VoiceConfig(recipients=["0801"])
    with pytest.raises(ValidationError):
        VoiceConfig(recipients=["+2348012345678"], quiet_hours_start=22)
    with pytest.raises(ValidationError):
        VoiceConfig(recipients=["+2348012345678"], language="xx")
    config = VoiceConfig(recipients=["+2348012345678"], quiet_hours_start=22, quiet_hours_end=6)
    assert config.quiet_hours_start == 22


def test_quiet_hours_wrap_midnight_in_local_time() -> None:
    config = VoiceConfig(recipients=["+2348012345678"], quiet_hours_start=22, quiet_hours_end=6)
    assert in_quiet_hours(config, datetime(2026, 9, 23, 23, 0, tzinfo=UTC), "UTC")
    assert in_quiet_hours(config, datetime(2026, 9, 23, 5, 59, tzinfo=UTC), "UTC")
    assert not in_quiet_hours(config, datetime(2026, 9, 23, 12, 0, tzinfo=UTC), "UTC")
    # 23:00 UTC is midnight in Lagos (UTC+1): still quiet. 04:30 UTC is 05:30 there: quiet.
    assert in_quiet_hours(config, datetime(2026, 9, 23, 4, 30, tzinfo=UTC), "Africa/Lagos")
    # 21:30 UTC is 22:30 in Lagos: quiet, though not in UTC.
    assert in_quiet_hours(config, datetime(2026, 9, 23, 21, 30, tzinfo=UTC), "Africa/Lagos")
    assert not in_quiet_hours(config, datetime(2026, 9, 23, 21, 30, tzinfo=UTC), "UTC")


async def test_voice_guards_in_order(runtime: FakeRuntime, monkeypatch: pytest.MonkeyPatch) -> None:
    handler = VoiceActionHandler()
    config = VoiceConfig(recipients=["+2348012345678"], quiet_hours_start=22, quiet_hours_end=6)
    target = "+2348012345678"
    noon = datetime(2026, 9, 23, 12, 0, tzinfo=UTC)
    night = datetime(2026, 9, 23, 23, 0, tzinfo=UTC)

    quiet = await handler.execute(make_ctx(), config, target, now=night)
    assert not quiet.ok and quiet.retryable is False and "quiet" in (quiet.error or "")

    dry = await handler.execute(make_ctx(), config, target, dry_run=True, now=noon)
    assert dry.ok

    monkeypatch.delenv("VOICE_REGISTRATION_CONFIRMED", raising=False)
    unregistered = await handler.execute(make_ctx(), config, target, now=noon)
    assert not unregistered.ok and "registration" in (unregistered.error or "")

    monkeypatch.setenv("VOICE_REGISTRATION_CONFIRMED", "true")
    runtime.refusal = "No active consent recorded for this number"
    refused = await handler.execute(make_ctx(), config, target, now=noon)
    assert not refused.ok and refused.retryable is False and "consent" in (refused.error or "")

    runtime.refusal = None
    monkeypatch.delenv("TWILIO_ACCOUNT_SID", raising=False)
    unconfigured = await handler.execute(make_ctx(), config, target, now=noon)
    assert "Twilio credentials" in (unconfigured.error or "")

    runtime.enabled = False
    assert "disabled" in ((await handler.execute(make_ctx(), config, target, now=noon)).error or "")


# ---------------------------------------------------------------- web push crypto

RFC_AUTH = "BTBZMqHH6r4Tts7J_aSIgg"
RFC_UA_PRIVATE = "q1dXpw3UpT5VOmu_cf_v6ih07Aems3njxI-JWgLcM94"
RFC_UA_PUBLIC = (
    "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4"
)
RFC_AS_PRIVATE = "yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"
RFC_SALT = "DGv6ra1nlYgDCS1FRnbzlw"
RFC_BODY = (
    "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27ml"
    "mlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A_yl95bQpu6cVPT"
    "pK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN"
)


def _private(value: str) -> ec.EllipticCurvePrivateKey:
    return ec.derive_private_key(int.from_bytes(b64url_decode(value), "big"), ec.SECP256R1())


def test_encryption_matches_rfc8291_vector() -> None:
    body = encrypt_payload(
        b"When I grow up, I want to be a watermelon",
        RFC_UA_PUBLIC,
        RFC_AUTH,
        server_key=_private(RFC_AS_PRIVATE),
        salt=b64url_decode(RFC_SALT),
    )
    assert b64url_encode(body) == RFC_BODY
    plain = decrypt_payload(body, _private(RFC_UA_PRIVATE), RFC_AUTH)
    assert plain == b"When I grow up, I want to be a watermelon"


def test_encryption_round_trip_random_keys() -> None:
    ua = ec.generate_private_key(ec.SECP256R1())
    from visionpilot_core.webpush import _public_bytes

    p256dh = b64url_encode(_public_bytes(ua.public_key()))
    auth = b64url_encode(b"0123456789abcdef")
    keys = VapidKeys.generate()
    headers, body = build_push_request(
        endpoint="https://push.example.net/abc",
        p256dh=p256dh,
        auth=auth,
        message={"title": "t", "body": "b"},
        keys=keys,
        subject="mailto:ops@example.com",
    )
    assert headers["Content-Encoding"] == "aes128gcm"
    assert json.loads(decrypt_payload(body, ua, auth)) == {"title": "t", "body": "b"}


def test_vapid_header_verifies() -> None:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

    keys = VapidKeys.generate()
    header = vapid_authorization(
        keys, "https://push.example.net/abc", "mailto:ops@example.com", now=1_000_000
    )
    token, public = header.removeprefix("vapid t=").split(", k=")
    assert public == keys.public_b64
    head, claims, signature = token.split(".")
    assert json.loads(b64url_decode(claims)) == {
        "aud": "https://push.example.net",
        "exp": 1_000_000 + 12 * 3600,
        "sub": "mailto:ops@example.com",
    }
    raw = b64url_decode(signature)
    der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    keys.private_key.public_key().verify(
        der, f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256())
    )
    assert VapidKeys.from_private_b64(keys.private_b64).public_b64 == keys.public_b64
