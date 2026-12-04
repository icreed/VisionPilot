"""Geometry, schedule, crypto, dedup, and action-handler behaviour."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from cryptography.exceptions import InvalidTag
from pydantic import ValidationError

from visionpilot_core import (
    Box,
    KeyConfigurationError,
    Point,
    Schedule,
    SecretDecryptionError,
    TimeRange,
    ZoneRef,
    backoff_delay_seconds,
    box_overlap_ratio,
    build_dedup_key,
    build_idempotency_key,
    decrypt_secret,
    encrypt_secret,
    generate_api_key,
    ground_anchor,
    is_within_schedule,
    overlaps_any_zone,
    point_in_polygon,
    redact_stream_url,
    sha256_hex,
)
from visionpilot_core.actions import (
    describe_actions,
    is_dry_run,
    require_action_handler,
    requires_human_confirmation,
)
from visionpilot_core.actions.base import ActionContext
from visionpilot_core.constants import RedisKeys, StorageKeys, Streams
from visionpilot_core.enums import ActionTier, UserRole

DRIVEWAY_POLYGON = [
    Point(x=0.15, y=0.45),
    Point(x=0.85, y=0.45),
    Point(x=0.95, y=0.95),
    Point(x=0.05, y=0.95),
]
DRIVEWAY = ZoneRef(id="z", name="Driveway", polygon=DRIVEWAY_POLYGON)

# 64 hex chars, test-only.
TEST_KEY = "00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff"


class TestGeometry:
    def test_point_in_polygon(self) -> None:
        assert point_in_polygon(Point(x=0.5, y=0.7), DRIVEWAY_POLYGON) is True
        assert point_in_polygon(Point(x=0.5, y=0.2), DRIVEWAY_POLYGON) is False
        assert point_in_polygon(Point(x=0.02, y=0.5), DRIVEWAY_POLYGON) is False

    def test_concave_polygon(self) -> None:
        """Real zones get drawn around awkward shapes, so concavity must work."""
        c_shape = [
            Point(x=0.1, y=0.1),
            Point(x=0.9, y=0.1),
            Point(x=0.9, y=0.3),
            Point(x=0.3, y=0.3),
            Point(x=0.3, y=0.7),
            Point(x=0.9, y=0.7),
            Point(x=0.9, y=0.9),
            Point(x=0.1, y=0.9),
        ]
        assert point_in_polygon(Point(x=0.2, y=0.5), c_shape) is True
        assert point_in_polygon(Point(x=0.6, y=0.5), c_shape) is False

    def test_ground_anchor_is_bottom_centre(self) -> None:
        anchor = ground_anchor(Box(x1=0.4, y1=0.2, x2=0.6, y2=0.8))
        assert anchor.x == pytest.approx(0.5)
        assert anchor.y == pytest.approx(0.8)

    def test_box_overlap_ratio(self) -> None:
        assert box_overlap_ratio(
            Box(x1=0.4, y1=0.6, x2=0.6, y2=0.8), DRIVEWAY_POLYGON
        ) == pytest.approx(1.0)
        assert box_overlap_ratio(
            Box(x1=0.4, y1=0.05, x2=0.6, y2=0.2), DRIVEWAY_POLYGON
        ) == pytest.approx(0.0)
        straddling = box_overlap_ratio(Box(x1=0.4, y1=0.35, x2=0.6, y2=0.6), DRIVEWAY_POLYGON)
        assert 0.0 < straddling < 1.0

    def test_upright_person_judged_by_their_feet(self) -> None:
        """A centroid would read someone leaning over the boundary as inside."""
        standing = Box(x1=0.45, y1=0.0, x2=0.55, y2=0.9)
        assert overlaps_any_zone(standing, [DRIVEWAY], 0.9) is True

    def test_balcony_is_excluded(self) -> None:
        assert overlaps_any_zone(Box(x1=0.45, y1=0.05, x2=0.55, y2=0.2), [DRIVEWAY], 0.2) is False

    def test_prone_subject_caught_by_area_overlap(self) -> None:
        """A fallen person's anchor can fall outside; area overlap is the backstop."""
        prone = Box(x1=0.3, y1=0.6, x2=0.7, y2=0.7)
        assert overlaps_any_zone(prone, [DRIVEWAY], 0.2) is True

    def test_no_zones_means_whole_frame(self) -> None:
        assert overlaps_any_zone(Box(x1=0, y1=0, x2=0.1, y2=0.1), [], 0.5) is True


class TestSchedule:
    """Midnight-wrapping windows are the norm for security monitoring, not an edge case."""

    @staticmethod
    def _at(hour: int, minute: int = 0, day: int = 18) -> datetime:
        return datetime(2026, 9, day, hour, minute, tzinfo=UTC)

    @pytest.fixture
    def overnight(self) -> Schedule:
        return Schedule(tz="UTC", ranges=[TimeRange(start="22:00", end="06:00")])

    @pytest.mark.parametrize(
        ("hour", "expected", "why"),
        [
            (23, True, "inside, before midnight"),
            (2, True, "inside, after midnight"),
            (14, False, "middle of the day"),
            (22, True, "start is inclusive"),
            (6, False, "end is exclusive"),
        ],
    )
    def test_wrap(self, overnight: Schedule, hour: int, expected: bool, why: str) -> None:
        assert is_within_schedule(overnight, self._at(hour)) is expected, why

    def test_none_means_always_active(self) -> None:
        assert is_within_schedule(None, self._at(14)) is True

    def test_wrapped_window_carries_previous_day(self) -> None:
        """A Friday 01:00 alert belongs to Thursday night, which is what users mean."""
        thursday_nights = Schedule(
            tz="UTC", days=[4], ranges=[TimeRange(start="22:00", end="06:00")]
        )
        friday_1am = self._at(1, day=18)
        assert friday_1am.isoweekday() == 5
        assert is_within_schedule(thursday_nights, friday_1am) is True

    def test_unknown_timezone_does_not_disable_monitoring(self) -> None:
        schedule = Schedule(tz="Mars/Olympus_Mons")
        assert is_within_schedule(schedule, self._at(3)) is True

    def test_days_without_ranges(self) -> None:
        weekend = Schedule(tz="UTC", days=[6, 7])
        saturday = datetime(2026, 9, 19, 12, tzinfo=UTC)
        assert saturday.isoweekday() == 6
        assert is_within_schedule(weekend, saturday) is True
        assert is_within_schedule(weekend, self._at(12)) is False

    def test_accepts_from_to_aliases(self) -> None:
        """Stored rows and API payloads use `from`/`to`, which are Python keywords."""
        schedule = Schedule.model_validate(
            {"tz": "UTC", "ranges": [{"from": "19:00", "to": "06:00"}]}
        )
        assert schedule.ranges is not None
        assert schedule.ranges[0].start == "19:00"


class TestCrypto:
    def test_round_trip(self) -> None:
        url = "rtsp://admin:hunter2@10.0.0.64:554/Streaming/Channels/101"
        assert decrypt_secret(encrypt_secret(url, TEST_KEY), TEST_KEY) == url

    def test_ciphertext_differs_each_time(self) -> None:
        """A fresh nonce per encryption; identical URLs must not produce identical rows."""
        a = encrypt_secret("rtsp://x/y", TEST_KEY)
        b = encrypt_secret("rtsp://x/y", TEST_KEY)
        assert a != b

    def test_tampering_is_detected(self) -> None:
        """GCM authenticates the ciphertext, so a flipped byte fails loudly."""
        sealed = encrypt_secret("rtsp://x/y", TEST_KEY)
        iv, body = sealed.split(":")
        flipped = body[:-2] + ("00" if body[-2:] != "00" else "11")
        with pytest.raises(SecretDecryptionError):
            decrypt_secret(f"{iv}:{flipped}", TEST_KEY)

    def test_wrong_key_fails(self) -> None:
        sealed = encrypt_secret("rtsp://x/y", TEST_KEY)
        other = "ff" * 32
        with pytest.raises(SecretDecryptionError):
            decrypt_secret(sealed, other)

    def test_malformed_payload_fails(self) -> None:
        """No iv:ciphertext separator, and non-hex bytes, are the same failure to a caller."""
        with pytest.raises(SecretDecryptionError):
            decrypt_secret("not-a-payload", TEST_KEY)
        with pytest.raises(SecretDecryptionError):
            decrypt_secret("zzzz:zzzz", TEST_KEY)

    def test_decrypt_failure_does_not_leak_crypto_backend(self) -> None:
        """Callers must never have to import from `cryptography` to handle a bad secret.

        AESGCM raises InvalidTag, which is not a ValueError and not part of our API. If this
        regresses, `trigger_cache` stops marking sources as ERROR and the exception escapes
        into the reconcile loop instead.
        """
        sealed = encrypt_secret("rtsp://x/y", TEST_KEY)
        try:
            decrypt_secret(sealed, "ff" * 32)
        except SecretDecryptionError as exc:
            assert type(exc).__module__.startswith("visionpilot_core")
            assert isinstance(exc.__cause__, InvalidTag)
        else:  # pragma: no cover
            pytest.fail("wrong key must raise")

    def test_short_key_rejected_at_use_time(self) -> None:
        with pytest.raises(KeyConfigurationError, match="64 hex"):
            encrypt_secret("x", "abcd")

    def test_key_errors_are_distinct_from_payload_errors(self) -> None:
        """A misconfigured service key is an operator problem; a bad ciphertext is data."""
        assert not issubclass(KeyConfigurationError, SecretDecryptionError)
        assert not issubclass(SecretDecryptionError, KeyConfigurationError)
        # Still a RuntimeError, so existing startup handling keeps working.
        assert issubclass(KeyConfigurationError, RuntimeError)

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("rtsp://admin:pw@10.0.0.5:554/h264", "rtsp://10.0.0.5:554/h264"),
            ("rtsp://10.0.0.5:554/h264", "rtsp://10.0.0.5:554/h264"),
            ("rtsps://user@cam.example.com/stream", "rtsps://cam.example.com/stream"),
        ],
    )
    def test_redaction_strips_credentials(self, raw: str, expected: str) -> None:
        assert redact_stream_url(raw) == expected

    def test_redaction_never_leaks_on_unparseable_input(self) -> None:
        """Some NVRs emit non-standard paths; a parser failure must not expose a password."""
        assert "hunter2" not in redact_stream_url("rtsp://admin:hunter2@@@broken")

    def test_api_key_shape(self) -> None:
        token, prefix, digest = generate_api_key()
        assert token.startswith(f"vp_{prefix}_")
        assert digest == sha256_hex(token)
        # Only the hash is stored, so the token must not be derivable from it.
        assert token not in digest


class TestDedup:
    def test_same_bucket_collapses(self) -> None:
        """Dozens of frames of one occurrence must produce one event."""
        base = 1_758_000_000_000
        assert build_dedup_key("trg_1", base) == build_dedup_key("trg_1", base + 3_000)

    def test_distant_frames_are_separate_events(self) -> None:
        base = 1_758_000_000_000
        assert build_dedup_key("trg_1", base) != build_dedup_key("trg_1", base + 60_000)

    def test_triggers_do_not_collide(self) -> None:
        base = 1_758_000_000_000
        assert build_dedup_key("trg_1", base) != build_dedup_key("trg_2", base)

    def test_idempotency_key_is_per_target(self) -> None:
        """Fan-out to two addresses must yield two independently retryable deliveries."""
        a = build_idempotency_key("evt_1", "act_1", "a@x.com")
        b = build_idempotency_key("evt_1", "act_1", "b@x.com")
        assert a != b
        assert a == build_idempotency_key("evt_1", "act_1", "a@x.com")

    def test_backoff_grows_and_is_jittered(self) -> None:
        """Without jitter, every pending delivery retries in lockstep after an outage."""
        samples = [backoff_delay_seconds(4) for _ in range(20)]
        assert len(set(samples)) > 1
        assert all(0 <= s <= 16 for s in samples)

    def test_backoff_is_capped(self) -> None:
        assert backoff_delay_seconds(50, cap_seconds=300) <= 300


class TestActions:
    def test_email_dedupes_and_normalises_targets(self) -> None:
        handler = require_action_handler("EMAIL")
        config = handler.parse_config({"recipients": ["A@x.com", "a@x.com", "b@x.com"]})
        assert handler.resolve_targets(config) == ["a@x.com", "b@x.com"]

    def test_sms_rejects_non_e164(self) -> None:
        handler = require_action_handler("SMS")
        with pytest.raises(ValidationError):
            handler.parse_config({"recipients": ["0801234567"]})

    def test_sms_accepts_international(self) -> None:
        handler = require_action_handler("SMS")
        config = handler.parse_config({"recipients": ["+2348012345678"]})
        assert handler.resolve_targets(config) == ["+2348012345678"]

    def test_sms_cannot_carry_a_clip(self) -> None:
        assert require_action_handler("SMS").supports_clip is False

    async def test_dry_run_reports_success_without_a_provider(self) -> None:
        handler = require_action_handler("EMAIL")
        config = handler.parse_config({"recipients": ["a@x.com"]})
        result = await handler.execute(_action_context(), config, "a@x.com", dry_run=True)
        assert result.ok is True
        assert result.provider_message_id is not None

    async def test_missing_credentials_is_permanent_not_retryable(self) -> None:
        """Retrying a configuration gap burns the budget a real outage needs."""
        handler = require_action_handler("EMAIL")
        config = handler.parse_config({"recipients": ["a@x.com"]})
        result = await handler.execute(_action_context(), config, "a@x.com", dry_run=False)
        assert result.ok is False
        assert result.retryable is False

    def test_sms_body_reserves_room_for_the_link(self) -> None:
        """Losing the tail of a sentence beats losing the link to the camera."""
        from visionpilot_core.actions.sms import SmsConfig, _render_body

        handler = require_action_handler("SMS")
        config = handler.parse_config({"recipients": ["+2348012345678"]})
        assert isinstance(config, SmsConfig)
        ctx = _action_context(summary="x" * 400)
        body = _render_body(ctx, config)
        assert ctx.event_url in body

    def test_catalog_lists_every_action_as_available(self) -> None:
        catalog = {entry["type"]: entry for entry in describe_actions()}
        assert catalog["EMAIL"]["available"] is True
        assert catalog["VOICE"]["available"] is True
        assert catalog["WEBHOOK"]["available"] is True
        assert catalog["PUSH"]["available"] is True
        # Physical world, so it can never be a plain notification.
        assert catalog["RELAY"]["available"] is True
        assert catalog["RELAY"]["tier"] == "PHYSICAL"

    def test_high_consequence_always_needs_a_human(self) -> None:
        assert requires_human_confirmation(ActionTier.HIGH_CONSEQUENCE) is True
        assert requires_human_confirmation(ActionTier.NOTIFY) is False

    def test_a_device_can_escalate_a_physical_action(self) -> None:
        """A strobe may fire on its own; a door lock on the same handler may not."""
        assert requires_human_confirmation(ActionTier.PHYSICAL, True) is True

    def test_dry_run_is_the_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A misconfigured deploy must not spam real people."""
        monkeypatch.delenv("NOTIFICATIONS_DRY_RUN", raising=False)
        assert is_dry_run() is True
        monkeypatch.setenv("NOTIFICATIONS_DRY_RUN", "false")
        assert is_dry_run() is False


class TestRoleHierarchy:
    def test_owner_subsumes_admin(self) -> None:
        """Encoded once, so a route guarded on ADMIN never locks out an owner."""
        assert "ADMIN" in UserRole.OWNER.implied
        assert "MEMBER" in UserRole.OWNER.implied

    def test_member_is_not_an_admin(self) -> None:
        assert "ADMIN" not in UserRole.MEMBER.implied


class TestKeyLayout:
    def test_stream_names(self) -> None:
        assert Streams.CANDIDATES == "vp:candidates"
        assert Streams.EVENTS == "vp:events"
        assert Streams.CLIP_REQUESTS == "vp:clips:requests"
        assert Streams.CLIPS_READY == "vp:clips:ready"
        assert Streams.SOURCE_CONTROL == "vp:sources:control"

    def test_redis_keys(self) -> None:
        assert RedisKeys.trigger_bundle("src_1") == "vp:bundle:src_1"
        assert RedisKeys.trigger_cooldown("trg_1") == "vp:cooldown:trg_1"
        assert RedisKeys.burst_mode("src_1") == "vp:burst:src_1"
        assert RedisKeys.ACTIVE_SOURCES == "vp:sources:active"

    def test_storage_layout(self) -> None:
        assert StorageKeys.frame("o", "s", "e") == "o/s/frames/e.jpg"
        assert StorageKeys.clip("o", "s", "e") == "o/s/clips/e.mp4"
        # Unpromoted candidates live under their own prefix so a lifecycle rule can expire
        # them; the retention reaper only ever sees frames attached to an Event.
        assert StorageKeys.candidate_frame("s", 42).startswith("_candidates/")


def _action_context(summary: str = "Person detected in Driveway") -> ActionContext:
    return ActionContext(
        event_id="evt_1",
        org_id="org_1",
        trigger_id="trg_1",
        trigger_name="After-hours driveway intrusion",
        source_id="src_1",
        source_name="Front Gate",
        preset_label="Person or vehicle in a zone",
        summary=summary,
        confidence=0.87,
        captured_at=datetime(2026, 9, 18, 2, 14, tzinfo=UTC),
        event_url="http://localhost:3000/events/evt_1",
        source_location="Main entrance",
        timezone="Africa/Lagos",
    )


# ---------------------------------------------------------------- connector channel and media


def _jpeg(width: int, height: int) -> bytes:
    import struct

    sof = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, height, width, 1) + b"\x01\x11\x00"
    return b"\xff\xd8" + sof + b"\xff\xd9"


def test_jpeg_dimensions_reads_size_and_rejects_junk() -> None:
    from visionpilot_core.media import jpeg_dimensions

    assert jpeg_dimensions(_jpeg(640, 480)) == (640, 480)
    assert jpeg_dimensions(b"") is None
    assert jpeg_dimensions(b"GIF89a....") is None
    assert jpeg_dimensions(b"\xff\xd8\xff\xd9") is None
    assert jpeg_dimensions(_jpeg(0, 10)) is None
    assert jpeg_dimensions(b"\xff\xd8\xff\xe0\x00") is None


def test_frame_signature_binds_body_source_and_time() -> None:
    from visionpilot_core import connector as proto

    key = b"k" * 32
    body = b"\xff\xd8abc"
    sig = proto.frame_signature(key, connector_id="c", source_id="s", ts=100, body=body)
    ok: dict[str, Any] = {
        "connector_id": "c",
        "source_id": "s",
        "ts": 100,
        "signature": sig,
        "body": body,
    }
    from datetime import UTC, datetime

    now = datetime.fromtimestamp(100, tz=UTC)
    assert proto.verify_frame(key, **ok, now=now) is None
    assert proto.verify_frame(key, **{**ok, "body": body + b"x"}, now=now) is not None
    assert proto.verify_frame(key, **{**ok, "source_id": "t"}, now=now) is not None
    assert proto.verify_frame(key, **{**ok, "ts": 101}, now=now) is not None
    assert proto.verify_frame(key, **ok, now=datetime.fromtimestamp(5000, tz=UTC)) is not None
    assert proto.verify_frame(b"z" * 32, **ok, now=now) is not None


class TestDiscoveryEncodingGuard:
    """Review gap 8: only UTF-8 datagrams are parsed, so UTF-16 cannot dodge the DOCTYPE check."""

    GOOD = (
        '<e:Envelope xmlns:e="http://www.w3.org/2003/05/soap-envelope" '
        'xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery">'
        "<e:Body><d:ProbeMatches><d:ProbeMatch>"
        "<d:XAddrs>http://10.0.0.5/onvif/device_service</d:XAddrs>"
        "</d:ProbeMatch></d:ProbeMatches></e:Body></e:Envelope>"
    )

    def test_utf8_is_accepted(self) -> None:
        from visionpilot_core.onvif_discovery import parse_probe_matches

        assert parse_probe_matches(self.GOOD.encode(), "10.0.0.5") is not None

    def test_utf16_documents_are_rejected_even_with_an_entity(self) -> None:
        from visionpilot_core.onvif_discovery import parse_probe_matches

        bomb = '<?xml version="1.0" encoding="utf-16"?><!DOCTYPE x [<!ENTITY a "aa">]>' + self.GOOD
        assert parse_probe_matches(bomb.encode("utf-16"), "10.0.0.5") is None
        # A clean UTF-16 document is refused too: the parser contract is UTF-8 only.
        assert parse_probe_matches(self.GOOD.encode("utf-16"), "10.0.0.5") is None
        assert parse_probe_matches(self.GOOD.encode("utf-16-le"), "10.0.0.5") is None

    def test_declared_non_utf8_encoding_is_rejected(self) -> None:
        from visionpilot_core.onvif_discovery import parse_probe_matches

        doc = '<?xml version="1.0" encoding="UTF-16"?>' + self.GOOD
        assert parse_probe_matches(doc.encode(), "10.0.0.5") is None
        ok = '<?xml version="1.0" encoding="UTF-8"?>' + self.GOOD
        assert parse_probe_matches(ok.encode(), "10.0.0.5") is not None
