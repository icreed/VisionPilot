"""Device protocol, safety rules, topics, adapters and the RELAY handler."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from visionpilot_core.actions import (
    PLANNED_ACTIONS,
    ActionContext,
    get_action_handler,
    list_action_handlers,
)
from visionpilot_core.actions.relay import (
    RelayActionHandler,
    RelayConfig,
    RelayOutcome,
    relay_command_id,
    set_relay_dispatcher,
)
from visionpilot_core.devices import protocol, topics
from visionpilot_core.devices.adapters import (
    AdapterConfigError,
    HomeAssistantAdapter,
    HttpRequest,
    HttpResponse,
    ShellyGen2Adapter,
    TasmotaAdapter,
    UnsafeTarget,
    WebhookAdapter,
)
from visionpilot_core.devices.safety import (
    DeviceSafety,
    SafetyError,
    check_tier_prerequisites,
    effective_tier,
    resolve_duration,
)
from visionpilot_core.enums import ActionTier, ActionType

KEY = bytes.fromhex("00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff")
NOW = datetime(2026, 9, 21, 12, 0, 0, tzinfo=UTC)


def _command(**overrides) -> protocol.CommandEnvelope:  # noqa: ANN003
    args: dict[str, Any] = {
        "device_id": "dev_1",
        "command_id": "cmd_12345678",
        "state": True,
        "duration_s": 20,
        "now": NOW,
        "nonce": "nonce-0001-abcd",
    }
    args.update(overrides)
    return protocol.build_command(KEY, **args)


class TestSignedCommands:
    def test_valid_command_verifies(self) -> None:
        assert protocol.verify_command(KEY, _command(), expected_device_id="dev_1", now=NOW) is None

    def test_known_vector_for_firmware_cross_test(self) -> None:
        """Fixed input and output, reusable by the firmware host tests as a protocol vector."""
        envelope = _command()
        assert protocol.canonical_json(
            {k: v for k, v in envelope.model_dump(mode="json").items() if k != "signature"}
        ) == (
            b'{"action":"relay.set","command_id":"cmd_12345678","device_id":"dev_1",'
            b'"expires_at":1789992030,"issued_at":1789992000,"nonce":"nonce-0001-abcd",'
            b'"params":{"duration_s":20,"state":true}}'
        )
        assert envelope.signature == (
            "47fc67c5e3dc803ef79fa66eb76bd4e3140270ebadffdd6c20c8c1b4955f5707"
        )

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("command_id", "cmd_other999"),
            ("expires_at", 4_000_000_000),
            ("nonce", "nonce-9999-zzzz"),
            ("params", {"state": True, "duration_s": 3600}),
        ],
    )
    def test_tampering_any_field_is_rejected(self, field: str, value: object) -> None:
        envelope = _command().model_copy(update={field: value})
        result = protocol.verify_command(KEY, envelope, expected_device_id="dev_1", now=NOW)
        assert result is protocol.Rejection.BAD_SIGNATURE

    def test_wrong_key_is_rejected(self) -> None:
        other = bytes(32)
        result = protocol.verify_command(other, _command(), expected_device_id="dev_1", now=NOW)
        assert result is protocol.Rejection.BAD_SIGNATURE

    def test_missing_signature_is_rejected(self) -> None:
        envelope = _command().model_copy(update={"signature": ""})
        result = protocol.verify_command(KEY, envelope, expected_device_id="dev_1", now=NOW)
        assert result is protocol.Rejection.BAD_SIGNATURE

    def test_expired_command_is_rejected(self) -> None:
        later = NOW + timedelta(seconds=protocol.DEFAULT_COMMAND_TTL_SECONDS + 1)
        result = protocol.verify_command(KEY, _command(), expected_device_id="dev_1", now=later)
        assert result is protocol.Rejection.EXPIRED

    def test_command_for_another_device_is_rejected(self) -> None:
        result = protocol.verify_command(KEY, _command(), expected_device_id="dev_2", now=NOW)
        assert result is protocol.Rejection.WRONG_DEVICE

    def test_replayed_nonce_is_rejected(self) -> None:
        window = protocol.NonceWindow()
        envelope = _command()
        assert (
            protocol.verify_command(
                KEY, envelope, expected_device_id="dev_1", nonces=window, now=NOW
            )
            is None
        )
        again = protocol.verify_command(
            KEY, envelope, expected_device_id="dev_1", nonces=window, now=NOW
        )
        assert again is protocol.Rejection.REPLAY

    def test_retry_with_same_command_id_and_fresh_nonce_is_not_a_replay(self) -> None:
        window = protocol.NonceWindow()
        first = _command(nonce="nonce-0001-abcd")
        retry = _command(nonce="nonce-0002-abcd")
        assert first.command_id == retry.command_id
        for envelope in (first, retry):
            assert (
                protocol.verify_command(
                    KEY, envelope, expected_device_id="dev_1", nonces=window, now=NOW
                )
                is None
            )

    def test_rejected_command_does_not_poison_the_nonce_window(self) -> None:
        window = protocol.NonceWindow()
        forged = _command().model_copy(update={"signature": "0" * 64})
        protocol.verify_command(KEY, forged, expected_device_id="dev_1", nonces=window, now=NOW)
        assert not window.seen(forged.nonce)

    def test_nonce_window_is_bounded(self) -> None:
        window = protocol.NonceWindow(size=3)
        for i in range(5):
            window.remember(f"n{i}")
        assert not window.seen("n0")
        assert window.seen("n4")

    def test_off_command_carries_no_duration(self) -> None:
        envelope = _command(state=False, duration_s=99)
        assert envelope.params == {"state": False, "duration_s": None}

    def test_garbage_does_not_raise(self) -> None:
        assert protocol.parse_command(b"not json") is None
        assert protocol.parse_command(b'{"device_id": 5}') is None


class TestDeviceReports:
    def test_state_report_verifies(self) -> None:
        report = protocol.build_state_report(KEY, device_id="dev_1", relay_on=True, now=NOW)
        assert protocol.verify_report(KEY, report, expected_device_id="dev_1", now=NOW) is None

    def test_tampered_state_is_rejected(self) -> None:
        report = protocol.build_state_report(KEY, device_id="dev_1", relay_on=False, now=NOW)
        forged = report.model_copy(update={"relay_on": True})
        result = protocol.verify_report(KEY, forged, expected_device_id="dev_1", now=NOW)
        assert result is protocol.Rejection.BAD_SIGNATURE

    def test_stale_report_is_rejected(self) -> None:
        report = protocol.build_state_report(KEY, device_id="dev_1", relay_on=True, now=NOW)
        later = NOW + timedelta(seconds=protocol.MAX_REPORT_SKEW_SECONDS + 5)
        result = protocol.verify_report(KEY, report, expected_device_id="dev_1", now=later)
        assert result is protocol.Rejection.EXPIRED

    def test_ack_roundtrip(self) -> None:
        ack = protocol.build_ack(
            KEY, device_id="dev_1", command_id="cmd_12345678", accepted=True, state=True, now=NOW
        )
        parsed = protocol.parse_report(protocol.AckMessage, ack.model_dump_json())
        assert parsed is not None
        assert protocol.verify_report(KEY, parsed, expected_device_id="dev_1", now=NOW) is None


class TestTopics:
    def test_layout(self) -> None:
        assert topics.cmd_topic("org_a", "dev_b") == "vp/org_a/dev_b/cmd"
        parsed = topics.parse_topic("vp/org_a/dev_b/ack")
        assert parsed is not None
        assert (parsed.org_id, parsed.device_id, parsed.leaf) == ("org_a", "dev_b", "ack")

    @pytest.mark.parametrize("bad", ["a/b", "a+b", "a#", "", "a b", "../x"])
    def test_unsafe_ids_cannot_build_a_topic(self, bad: str) -> None:
        with pytest.raises(topics.InvalidTopicId):
            topics.cmd_topic("org_a", bad)

    @pytest.mark.parametrize(
        "bad",
        ["vp/org/dev/cmd", "vp/org/dev", "vp/org/dev/ack/extra", "x/org/dev/ack", "vp/+/dev/ack"],
    )
    def test_inbound_parser_rejects_foreign_topics(self, bad: str) -> None:
        assert topics.parse_topic(bad) is None

    def test_device_acl_has_no_wildcards_and_no_cmd_write(self) -> None:
        lines = topics.device_acl_lines("org_a", "dev_b")
        assert "topic read vp/org_a/dev_b/cmd" in lines
        assert not any(("+" in line or "#" in line) for line in lines)
        assert "topic write vp/org_a/dev_b/cmd" not in lines


class TestSafety:
    def test_physical_needs_fail_safe(self) -> None:
        device = DeviceSafety(
            fail_safe_configured=False, max_on_seconds=60, requires_confirmation=False
        )
        with pytest.raises(SafetyError, match="fail-safe"):
            check_tier_prerequisites(ActionTier.PHYSICAL, device)
        with pytest.raises(SafetyError):
            check_tier_prerequisites(ActionTier.HIGH_CONSEQUENCE, device)
        check_tier_prerequisites(ActionTier.NOTIFY, device)

    def test_configured_device_passes(self) -> None:
        device = DeviceSafety(
            fail_safe_configured=True, max_on_seconds=60, requires_confirmation=False
        )
        check_tier_prerequisites(ActionTier.PHYSICAL, device)

    def test_revoked_device_is_refused(self) -> None:
        device = DeviceSafety(True, 60, False, revoked=True)
        with pytest.raises(SafetyError):
            check_tier_prerequisites(ActionTier.PHYSICAL, device)

    def test_confirmation_flag_escalates_the_tier(self) -> None:
        assert effective_tier(ActionTier.PHYSICAL, True) is ActionTier.HIGH_CONSEQUENCE
        assert effective_tier(ActionTier.PHYSICAL, False) is ActionTier.PHYSICAL

    def test_duration_is_required_and_capped(self) -> None:
        assert resolve_duration(True, 500, 60) == 60
        assert resolve_duration(True, 20, 60) == 20
        assert resolve_duration(True, 99_999, 99_999) == 3600
        assert resolve_duration(False, None, 60) is None
        with pytest.raises(SafetyError):
            resolve_duration(True, None, 60)


class _Recorder:
    def __init__(self, status: int = 200, body: bytes = b"{}") -> None:
        self.requests: list[HttpRequest] = []
        self.response = HttpResponse(status, body)

    async def __call__(self, request: HttpRequest) -> HttpResponse:
        self.requests.append(request)
        return self.response


class TestAdapters:
    async def test_shelly_gen2_request(self) -> None:
        sender = _Recorder()
        result = await ShellyGen2Adapter().set_state(
            sender, "https://shelly.example.com/", {"channel": 1}, "tok", True, 30
        )
        request = sender.requests[0]
        assert (
            request.url == "https://shelly.example.com/rpc/Switch.Set?id=1&on=true&toggle_after=30"
        )
        assert request.headers["Authorization"] == "Bearer tok"
        assert result.ok

    async def test_tasmota_sets_pulse_time_for_the_timer(self) -> None:
        sender = _Recorder(body=b'{"POWER":"ON"}')
        result = await TasmotaAdapter().set_state(
            sender, "https://tas.example.com", {}, "pw", True, 30
        )
        assert "PulseTime1%20130" in sender.requests[0].url
        assert sender.requests[0].headers["Authorization"].startswith("Basic ")
        assert result.ok and result.state is True

    async def test_tasmota_state_mismatch_is_a_failure(self) -> None:
        sender = _Recorder(body=b'{"POWER":"OFF"}')
        result = await TasmotaAdapter().set_state(
            sender, "https://tas.example.com", {}, None, True, 30
        )
        assert not result.ok

    async def test_home_assistant_request_and_state_check(self) -> None:
        sender = _Recorder(body=b'[{"entity_id":"switch.siren","state":"on"}]')
        adapter = HomeAssistantAdapter()
        config = {"entity_id": "switch.siren"}
        adapter.validate_config("https://ha.example.com", config)
        result = await adapter.set_state(sender, "https://ha.example.com", config, "llt", True, 10)
        request = sender.requests[0]
        assert request.url == "https://ha.example.com/api/services/switch/turn_on"
        assert request.headers["Authorization"] == "Bearer llt"
        assert b"switch.siren" in (request.body or b"")
        assert result.ok

    async def test_home_assistant_reports_mismatch(self) -> None:
        sender = _Recorder(body=b'[{"entity_id":"switch.siren","state":"off"}]')
        result = await HomeAssistantAdapter().set_state(
            sender, "https://ha.example.com", {"entity_id": "switch.siren"}, None, True, 10
        )
        assert not result.ok

    async def test_webhook_templates_url_and_body(self) -> None:
        sender = _Recorder()
        config = {"method": "POST", "body_template": '{"on": {{state_bool}}, "s": {{duration_s}}}'}
        await WebhookAdapter().set_state(
            sender, "https://hooks.example.com/{{state}}", config, "secret", True, 15
        )
        request = sender.requests[0]
        assert request.url == "https://hooks.example.com/on"
        assert request.body == b'{"on": true, "s": 15}'
        assert request.headers["Authorization"] == "secret"

    @pytest.mark.parametrize(
        ("status", "retryable"),
        [(401, False), (404, False), (400, False), (503, True), (429, True)],
    )
    async def test_http_errors_map_to_retry_semantics(self, status: int, retryable: bool) -> None:
        result = await WebhookAdapter().set_state(
            _Recorder(status), "https://h.example.com", {}, None, True, 5
        )
        assert not result.ok
        assert result.retryable is retryable

    async def test_blocked_target_is_permanent(self) -> None:
        async def blocked(request: HttpRequest) -> HttpResponse:
            raise UnsafeTarget("target resolves to a non-public address")

        result = await WebhookAdapter().set_state(
            blocked, "https://x.example.com", {}, None, True, 5
        )
        assert not result.ok and not result.retryable

    async def test_network_error_is_retryable(self) -> None:
        async def broken(request: HttpRequest) -> HttpResponse:
            raise ConnectionError("down")

        result = await WebhookAdapter().set_state(
            broken, "https://x.example.com", {}, None, True, 5
        )
        assert not result.ok and result.retryable

    def test_registration_validation(self) -> None:
        with pytest.raises(AdapterConfigError):
            WebhookAdapter().validate_config("http://plain.example.com", {})
        with pytest.raises(AdapterConfigError):
            WebhookAdapter().validate_config("https://x.example.com", {"method": "DELETE"})
        with pytest.raises(AdapterConfigError):
            WebhookAdapter().validate_config(
                "https://x.example.com", {"headers": {"Host": "internal"}}
            )
        with pytest.raises(AdapterConfigError):
            HomeAssistantAdapter().validate_config("https://ha.example.com", {})


def _ctx() -> ActionContext:
    return ActionContext(
        event_id="evt_1",
        org_id="org_1",
        trigger_id="trg_1",
        trigger_name="t",
        source_id="src_1",
        source_name="Gate",
        preset_label="Person",
        summary="s",
        confidence=0.9,
        captured_at=NOW,
        event_url="http://x/events/evt_1",
    )


class _FakeDispatcher:
    def __init__(self, outcome: RelayOutcome) -> None:
        self.outcome = outcome
        self.calls: list[dict] = []

    async def dispatch(self, **kwargs) -> RelayOutcome:  # noqa: ANN003
        self.calls.append(kwargs)
        return self.outcome


class TestRelayHandler:
    @pytest.fixture(autouse=True)
    def _reset(self):  # noqa: ANN202
        yield
        set_relay_dispatcher(None)

    def test_registered_and_no_longer_planned(self) -> None:
        assert any(isinstance(h, RelayActionHandler) for h in list_action_handlers())
        assert get_action_handler(ActionType.RELAY) is not None
        assert all(p["type"] != "RELAY" for p in PLANNED_ACTIONS)
        assert RelayActionHandler.tier is ActionTier.PHYSICAL

    def test_on_requires_a_duration_and_it_is_capped(self) -> None:
        with pytest.raises(ValueError, match="durationSeconds"):
            RelayConfig.model_validate(
                {"deviceId": "dev_1", "state": True, "durationSeconds": None}
            )
        with pytest.raises(ValueError):
            RelayConfig.model_validate({"deviceId": "dev_1", "durationSeconds": 99_999})
        off = RelayConfig.model_validate({"deviceId": "dev_1", "state": False})
        assert off.duration_seconds is None

    def test_targets_and_camel_case_dump(self) -> None:
        handler = RelayActionHandler()
        config = handler.parse_config({"deviceId": "dev_1", "durationSeconds": 12})
        assert handler.resolve_targets(config) == ["dev_1"]
        assert handler.dump_config(config)["deviceId"] == "dev_1"

    def test_command_id_is_stable_per_action_and_changes_with_inputs(self) -> None:
        a = relay_command_id("evt_1", "trg_1", "dev_1", True, 30)
        assert a == relay_command_id("evt_1", "trg_1", "dev_1", True, 30)
        assert a != relay_command_id("evt_2", "trg_1", "dev_1", True, 30)
        assert a != relay_command_id("evt_1", "trg_1", "dev_1", False, None)

    async def test_ok_outcome_is_delivered(self) -> None:
        dispatcher = _FakeDispatcher(RelayOutcome(True, "cmd_x"))
        set_relay_dispatcher(dispatcher)
        handler = RelayActionHandler()
        config = handler.parse_config({"deviceId": "dev_1", "durationSeconds": 12})
        result = await handler.execute(_ctx(), config, "dev_1")
        assert result.ok and result.delivered
        assert dispatcher.calls[0]["duration_s"] == 12
        assert dispatcher.calls[0]["command_id"].startswith("cmd_")

    async def test_timeout_is_retryable_and_rejection_is_permanent(self) -> None:
        handler = RelayActionHandler()
        config = handler.parse_config({"deviceId": "dev_1"})
        set_relay_dispatcher(_FakeDispatcher(RelayOutcome(False, "c", "no ack", True)))
        timeout = await handler.execute(_ctx(), config, "dev_1")
        assert not timeout.ok and timeout.retryable and not timeout.delivered
        set_relay_dispatcher(_FakeDispatcher(RelayOutcome(False, "c", "rejected", False)))
        rejected = await handler.execute(_ctx(), config, "dev_1")
        assert not rejected.ok and not rejected.retryable

    async def test_dry_run_never_dispatches(self) -> None:
        dispatcher = _FakeDispatcher(RelayOutcome(True))
        set_relay_dispatcher(dispatcher)
        handler = RelayActionHandler()
        config = handler.parse_config({"deviceId": "dev_1"})
        result = await handler.execute(_ctx(), config, "dev_1", dry_run=True)
        assert result.ok and not result.delivered
        assert dispatcher.calls == []

    async def test_no_dispatcher_is_a_retryable_failure(self) -> None:
        handler = RelayActionHandler()
        config = handler.parse_config({"deviceId": "dev_1"})
        result = await handler.execute(_ctx(), config, "dev_1")
        assert not result.ok and result.retryable
