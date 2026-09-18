"""Cross-language contract tests.

Every payload below is written as the TypeScript side actually emits it — camelCase
keys, real preset ids, real plan shapes. These tests are the guard against the one
failure mode this architecture is most exposed to: the Zod schemas in
``packages/shared`` and the Pydantic models here drifting apart, which would surface in
production as a worker silently dropping messages.

Run: pytest packages/contracts-py
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
from visionpilot_contracts import (
    REDIS_KEYS,
    STORAGE_KEYS,
    STREAMS,
    CandidateFrame,
    ClipReady,
    ClipRequest,
    InferenceResult,
    SourceControl,
    TriggerBundle,
    is_within_schedule,
)
from visionpilot_contracts.messages import Schedule, TimeRange


@pytest.fixture
def bundle_payload() -> dict:
    """Exactly what TriggerCacheService.publish() writes to vp:bundle:{sourceId}."""
    return {
        "v": 1,
        "sourceId": "src_1",
        "orgId": "org_1",
        "streamUrl": "rtsp://user:pw@10.0.0.5:554/h264",
        "sampleFps": 3,
        "burstFps": 10,
        "timezone": "Africa/Lagos",
        "revision": 1758000000000,
        "triggers": [
            {
                "id": "trg_1",
                "presetId": "loitering",
                "enabled": True,
                "confidenceThreshold": 0.55,
                "cooldownSeconds": 300,
                "contextPrompt": None,
                "config": {"dwellSeconds": 45, "classes": ["person"]},
                "schedule": {
                    "tz": "Africa/Lagos",
                    "ranges": [{"from": "19:00", "to": "06:00"}],
                },
                "zones": [
                    {
                        "id": "zone_1",
                        "name": "Driveway",
                        "polygon": [
                            {"x": 0.15, "y": 0.45},
                            {"x": 0.85, "y": 0.45},
                            {"x": 0.95, "y": 0.95},
                            {"x": 0.05, "y": 0.95},
                        ],
                    }
                ],
                "plan": {
                    "stages": [
                        {
                            "stage": "STAGE_1_DETECT",
                            "capability": "OBJECT_DETECTION",
                            "classes": ["person"],
                            "minConfidence": 0.4,
                        }
                    ]
                },
            }
        ],
    }


class TestTriggerBundle:
    def test_parses(self, bundle_payload: dict) -> None:
        bundle = TriggerBundle.model_validate(bundle_payload)
        trigger = bundle.triggers[0]
        assert trigger.plan.stages[0].stage == "STAGE_1_DETECT"
        assert trigger.zones[0].polygon[0].x == 0.15

    def test_from_is_aliased(self, bundle_payload: dict) -> None:
        """`from` is a Python keyword, so it must be aliased to `from_`."""
        bundle = TriggerBundle.model_validate(bundle_payload)
        assert bundle.triggers[0].schedule is not None
        assert bundle.triggers[0].schedule.ranges[0].from_ == "19:00"

    def test_three_stage_plan(self, bundle_payload: dict) -> None:
        """fall_detected exercises all three stages and the discriminated union."""
        payload = json.loads(json.dumps(bundle_payload))
        trigger = payload["triggers"][0]
        trigger["presetId"] = "fall_detected"
        trigger["contextPrompt"] = "Maintenance crew kneeling is not a fall."
        trigger["plan"]["stages"] = [
            {
                "stage": "STAGE_1_DETECT",
                "capability": "OBJECT_DETECTION",
                "classes": ["person"],
                "minConfidence": 0.35,
            },
            {
                "stage": "STAGE_2_SPECIALIST",
                "capability": "POSE_ESTIMATION",
                "minConfidence": 0.35,
            },
            {
                "stage": "STAGE_3_VLM",
                "capability": "VISION_LANGUAGE",
                "prompt": "Is this person on the ground?",
                "userContext": "Maintenance crew kneeling is not a fall.",
                "maxFrames": 1,
            },
        ]
        bundle = TriggerBundle.model_validate(payload)
        assert [s.stage for s in bundle.triggers[0].plan.stages] == [
            "STAGE_1_DETECT",
            "STAGE_2_SPECIALIST",
            "STAGE_3_VLM",
        ]

    def test_rejects_unknown_stage(self, bundle_payload: dict) -> None:
        payload = json.loads(json.dumps(bundle_payload))
        payload["triggers"][0]["plan"]["stages"] = [
            {"stage": "STAGE_9_MAGIC", "capability": "OBJECT_DETECTION"}
        ]
        with pytest.raises(Exception):
            TriggerBundle.model_validate(payload)


class TestCandidateFrame:
    def test_round_trip(self) -> None:
        frame = CandidateFrame(
            v=1,
            sourceId="src_1",
            orgId="org_1",
            capturedAtMs=1758000000000,
            frameKey=STORAGE_KEYS.candidate_frame("src_1", 1758000000000),
            frameWidth=1280,
            frameHeight=720,
            motionScore=0.0123,
            triggerIds=["trg_1"],
        )
        wire = json.loads(json.dumps(frame.model_dump(mode="json", exclude_none=True)))
        assert CandidateFrame.model_validate(wire).frameKey == (
            "_candidates/src_1/1758000000000.jpg"
        )

    def test_requires_at_least_one_trigger(self) -> None:
        """A candidate with no triggers is wasted GPU time and must not be publishable."""
        with pytest.raises(Exception):
            CandidateFrame(
                v=1,
                sourceId="s",
                orgId="o",
                capturedAtMs=1,
                frameKey="k",
                frameWidth=1,
                frameHeight=1,
                motionScore=0.1,
                triggerIds=[],
            )

    def test_rejects_unknown_field(self) -> None:
        """Strict models: a field added on the TS side must fail loudly on deploy."""
        with pytest.raises(Exception):
            CandidateFrame.model_validate(
                {
                    "v": 1,
                    "sourceId": "s",
                    "orgId": "o",
                    "capturedAtMs": 1,
                    "frameKey": "k",
                    "frameWidth": 1,
                    "frameHeight": 1,
                    "motionScore": 0.1,
                    "triggerIds": ["t"],
                    "somethingNew": True,
                }
            )


class TestInferenceResult:
    def test_full_cascade_round_trip(self) -> None:
        result = InferenceResult(
            v=1,
            orgId="org_1",
            sourceId="src_1",
            triggerId="trg_1",
            capturedAtMs=1758000000000,
            deepestStage="STAGE_3_VLM",
            frameKey="_candidates/src_1/1758000000000.jpg",
            frameWidth=1280,
            frameHeight=720,
            motionScore=0.02,
            detections=[
                {
                    "label": "person",
                    "confidence": 0.91,
                    "box": {"x1": 0.4, "y1": 0.3, "x2": 0.5, "y2": 0.8},
                    "trackId": "7",
                }
            ],
            poses=[
                {
                    "box": {"x1": 0.4, "y1": 0.3, "x2": 0.5, "y2": 0.8},
                    "confidence": 0.88,
                    "keypoints": [
                        {"name": "left_shoulder", "x": 0.43, "y": 0.4, "confidence": 0.9}
                    ],
                }
            ],
            vlm={
                "matches": True,
                "confidence": 0.82,
                "explanation": "A person is lying on the driveway.",
            },
            bindingIds={"OBJECT_DETECTION": "mb_1", "VISION_LANGUAGE": "mb_3"},
            latencyMs=1480.5,
        )
        wire = json.loads(json.dumps(result.model_dump(mode="json", exclude_none=True)))
        assert wire["vlm"]["matches"] is True
        assert wire["bindingIds"]["OBJECT_DETECTION"] == "mb_1"
        InferenceResult.model_validate(wire)

    def test_stage_1_only_result(self) -> None:
        """Early exit at Stage 1 — no poses, no VLM. Must still be valid."""
        result = InferenceResult(
            v=1,
            orgId="org_1",
            sourceId="src_1",
            triggerId="trg_1",
            capturedAtMs=1,
            deepestStage="STAGE_1_DETECT",
            frameKey="k",
            frameWidth=1280,
            frameHeight=720,
            detections=[],
        )
        assert result.poses is None
        assert result.vlm is None

    def test_carries_no_verdict(self) -> None:
        """Interpretation is the API's job; a verdict here would mean duplicated logic."""
        assert not hasattr(InferenceResult, "matched")
        assert "summary" not in InferenceResult.model_fields


class TestClips:
    def test_request_and_ready(self) -> None:
        request = ClipRequest(
            v=1,
            eventId="evt_1",
            orgId="org_1",
            sourceId="src_1",
            centerMs=1758000000000,
            preSeconds=5,
            postSeconds=5,
            storageKey=STORAGE_KEYS.clip("org_1", "src_1", "evt_1"),
        )
        assert request.storageKey == "org_1/src_1/clips/evt_1.mp4"

        ready = ClipReady(
            v=1,
            eventId="evt_1",
            ok=True,
            storageKey=request.storageKey,
            durationMs=10_000,
            bytes=482_913,
        )
        assert ready.ok is True

    def test_failure_shape(self) -> None:
        ready = ClipReady(
            v=1,
            eventId="evt_1",
            ok=False,
            storageKey=None,
            durationMs=None,
            bytes=None,
            error="Ring buffer rolled over",
        )
        assert ready.storageKey is None


class TestSourceControl:
    @pytest.mark.parametrize("action", ["UPSERT", "REMOVE", "RELOAD_TRIGGERS"])
    def test_actions(self, action: str) -> None:
        control = SourceControl.model_validate(
            {"v": 1, "action": action, "sourceId": "src_1", "orgId": "org_1"}
        )
        assert control.action == action


class TestSchedule:
    """Midnight-wrapping windows are the norm for security monitoring, not an edge case."""

    @staticmethod
    def _at(hour: int, minute: int = 0, day: int = 18) -> datetime:
        return datetime(2026, 9, day, hour, minute, tzinfo=timezone.utc)

    @pytest.fixture
    def overnight(self) -> Schedule:
        return Schedule(tz="UTC", ranges=[TimeRange(**{"from": "22:00", "to": "06:00"})])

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
    def test_wrap(
        self, overnight: Schedule, hour: int, expected: bool, why: str
    ) -> None:
        assert is_within_schedule(overnight, self._at(hour)) is expected, why

    def test_none_means_always(self) -> None:
        assert is_within_schedule(None, self._at(14)) is True

    def test_wrapped_window_carries_previous_day(self) -> None:
        """A Friday 01:00 alert belongs to Thursday night, which is what users mean."""
        thursday_only = Schedule(
            tz="UTC", days=[4], ranges=[TimeRange(**{"from": "22:00", "to": "06:00"})]
        )
        friday_1am = self._at(1, day=18)
        assert friday_1am.isoweekday() == 5
        assert is_within_schedule(thursday_only, friday_1am) is True

    def test_unknown_timezone_falls_back(self) -> None:
        """An unknown zone must not silently disable monitoring."""
        schedule = Schedule(tz="Mars/Olympus_Mons", ranges=None, days=None)
        assert is_within_schedule(schedule, self._at(3)) is True

    def test_days_only(self) -> None:
        weekend = Schedule(tz="UTC", days=[6, 7])
        saturday = datetime(2026, 9, 19, 12, tzinfo=timezone.utc)
        assert saturday.isoweekday() == 6
        assert is_within_schedule(weekend, saturday) is True
        assert is_within_schedule(weekend, self._at(12)) is False  # Friday


class TestKeys:
    def test_match_typescript(self) -> None:
        assert STREAMS.CANDIDATES == "vp:candidates"
        assert STREAMS.EVENTS == "vp:events"
        assert STREAMS.CLIP_REQUESTS == "vp:clips:requests"
        assert STREAMS.CLIPS_READY == "vp:clips:ready"
        assert STREAMS.SOURCE_CONTROL == "vp:sources:control"
        assert REDIS_KEYS.trigger_bundle("src_1") == "vp:bundle:src_1"
        assert REDIS_KEYS.trigger_cooldown("trg_1") == "vp:cooldown:trg_1"
        assert REDIS_KEYS.burst_mode("src_1") == "vp:burst:src_1"
        assert REDIS_KEYS.ACTIVE_SOURCES == "vp:sources:active"

    def test_storage_layout(self) -> None:
        assert STORAGE_KEYS.frame("o", "s", "e") == "o/s/frames/e.jpg"
        assert STORAGE_KEYS.thumbnail("o", "s", "e") == "o/s/thumbs/e.jpg"
        assert STORAGE_KEYS.clip("o", "s", "e") == "o/s/clips/e.mp4"
        assert STORAGE_KEYS.candidate_frame("s", 42) == "_candidates/s/42.jpg"



class TestStage3Gate:
    """`requireZoneOverlap` is the gate that keeps Stage 3 affordable."""

    @staticmethod
    def _stage3(**extra: object) -> dict:
        return {
            "stage": "STAGE_3_VLM",
            "capability": "VISION_LANGUAGE",
            "prompt": "Is this a real match?",
            "maxFrames": 1,
            **extra,
        }

    def test_gate_is_optional(self) -> None:
        """Older plans without the field must still parse."""
        from visionpilot_contracts import Stage3Request

        assert Stage3Request.model_validate(self._stage3()).requireZoneOverlap is None

    def test_gate_round_trips(self) -> None:
        from visionpilot_contracts import Stage3Request

        request = Stage3Request.model_validate(self._stage3(requireZoneOverlap=0.2))
        assert request.requireZoneOverlap == 0.2

    @pytest.mark.parametrize("bad", [-0.1, 1.5])
    def test_gate_must_be_a_ratio(self, bad: float) -> None:
        from visionpilot_contracts import Stage3Request

        with pytest.raises(Exception):
            Stage3Request.model_validate(self._stage3(requireZoneOverlap=bad))


class TestGeometry:
    """Must agree with `packages/shared/src/geometry.ts` — the zone gate depends on it."""

    @staticmethod
    def _driveway() -> list:
        from visionpilot_contracts import Point

        # Lower-middle of the frame, matching the seeded "Driveway" zone.
        return [
            Point(x=0.15, y=0.45),
            Point(x=0.85, y=0.45),
            Point(x=0.95, y=0.95),
            Point(x=0.05, y=0.95),
        ]

    def test_point_in_polygon(self) -> None:
        from visionpilot_contracts import Point, point_in_polygon

        zone = self._driveway()
        assert point_in_polygon(Point(x=0.5, y=0.7), zone) is True
        assert point_in_polygon(Point(x=0.5, y=0.2), zone) is False, "above the zone"
        assert point_in_polygon(Point(x=0.02, y=0.5), zone) is False, "left of the zone"

    def test_concave_polygon(self) -> None:
        """Real zones are drawn around awkward shapes, so concavity must work."""
        from visionpilot_contracts import Point, point_in_polygon

        # A C-shape opening to the right.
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
        assert point_in_polygon(Point(x=0.2, y=0.5), c_shape) is True, "inside the spine"
        assert point_in_polygon(Point(x=0.6, y=0.5), c_shape) is False, "in the notch"

    def test_ground_anchor_is_bottom_centre(self) -> None:
        from visionpilot_contracts import Box, ground_anchor

        anchor = ground_anchor(Box(x1=0.4, y1=0.2, x2=0.6, y2=0.8))
        assert anchor.x == pytest.approx(0.5)
        assert anchor.y == pytest.approx(0.8)

    def test_box_overlap_ratio(self) -> None:
        from visionpilot_contracts import Box, box_overlap_ratio

        zone = self._driveway()
        fully_inside = box_overlap_ratio(Box(x1=0.4, y1=0.6, x2=0.6, y2=0.8), zone)
        fully_outside = box_overlap_ratio(Box(x1=0.4, y1=0.05, x2=0.6, y2=0.2), zone)
        straddling = box_overlap_ratio(Box(x1=0.4, y1=0.35, x2=0.6, y2=0.6), zone)

        assert fully_inside == pytest.approx(1.0)
        assert fully_outside == pytest.approx(0.0)
        assert 0.0 < straddling < 1.0

    def test_overlaps_any_zone_uses_ground_anchor(self) -> None:
        """An upright person is judged by where their feet are, not their centroid."""
        from visionpilot_contracts import Box, overlaps_any_zone, ZoneRef

        zone = ZoneRef(id="z", name="Driveway", polygon=self._driveway())

        # Tall box: centroid at y=0.45 (on the boundary), feet at y=0.9 (inside).
        standing = Box(x1=0.45, y1=0.0, x2=0.55, y2=0.9)
        assert overlaps_any_zone(standing, [zone], 0.9) is True

        # Entirely above the zone.
        balcony = Box(x1=0.45, y1=0.05, x2=0.55, y2=0.2)
        assert overlaps_any_zone(balcony, [zone], 0.2) is False

    def test_no_zones_means_whole_frame(self) -> None:
        from visionpilot_contracts import Box, overlaps_any_zone

        assert overlaps_any_zone(Box(x1=0, y1=0, x2=0.1, y2=0.1), [], 0.5) is True

    def test_prone_subject_caught_by_area_overlap(self) -> None:
        """A fallen person's anchor can fall outside; area overlap is the backstop."""
        from visionpilot_contracts import Box, overlaps_any_zone, ZoneRef

        zone = ZoneRef(id="z", name="Driveway", polygon=self._driveway())
        # Wide, flat box sitting inside the zone vertically.
        prone = Box(x1=0.3, y1=0.6, x2=0.7, y2=0.7)
        assert overlaps_any_zone(prone, [zone], 0.2) is True
