"""Preset behaviour.

These are the rules that decide whether a customer gets woken up at 3am, so they are tested
against constructed frames rather than trusted to review. The old cross-language drift suite
is gone — with one Python definition there are no longer two sides to drift apart.
"""

from __future__ import annotations

from visionpilot_core.contracts import (
    Box,
    Detection,
    Keypoint,
    Point,
    Pose,
    StageResults,
    VlmVerdict,
    ZoneRef,
)
from visionpilot_core.presets import PRESET_LIST, PresetContext, require_preset
from visionpilot_core.presets.support import blend_vlm_verdict, subject_key
from visionpilot_core.state import InMemoryPresetState

# Lower-middle of the frame, matching the seeded "Driveway" zone.
DRIVEWAY = ZoneRef(
    id="zone_1",
    name="Driveway",
    polygon=[
        Point(x=0.15, y=0.45),
        Point(x=0.85, y=0.45),
        Point(x=0.95, y=0.95),
        Point(x=0.05, y=0.95),
    ],
)


def person(
    confidence: float = 0.9,
    *,
    x1: float = 0.4,
    y1: float = 0.5,
    x2: float = 0.5,
    y2: float = 0.9,
    track_id: str | None = None,
) -> Detection:
    return Detection(
        label="person",
        confidence=confidence,
        box=Box(x1=x1, y1=y1, x2=x2, y2=y2),
        track_id=track_id,
    )


def results(
    *,
    detections: list[Detection] | None = None,
    poses: list[Pose] | None = None,
    vlm: VlmVerdict | None = None,
    captured_at_ms: int = 1_758_000_000_000,
) -> StageResults:
    return StageResults(
        captured_at_ms=captured_at_ms,
        frame_width=1280,
        frame_height=720,
        detections=detections or [],
        poses=poses or [],
        vlm=vlm,
    )


def context(
    preset_id: str,
    *,
    config: dict | None = None,
    zones: list[ZoneRef] | None = None,
    stage_results: StageResults | None = None,
    state: InMemoryPresetState | None = None,
    context_prompt: str | None = None,
) -> PresetContext:
    preset = require_preset(preset_id)
    return PresetContext(
        trigger_id="trg_1",
        config=preset.parse_config(config or {}),
        results=stage_results or results(),
        state=state or InMemoryPresetState(),
        zones=zones or [],
        context_prompt=context_prompt,
    )


class TestRegistry:
    def test_ids_are_unique_and_stable(self) -> None:
        ids = [p.id for p in PRESET_LIST]
        assert len(ids) == len(set(ids))
        # These are persisted on Trigger.preset_id, so renaming one orphans live triggers.
        assert set(ids) == {"person_in_zone", "loitering", "fall_detected"}

    def test_every_preset_exposes_a_form_schema(self) -> None:
        """A preset with no renderable schema would ship a blank config step."""
        for preset in PRESET_LIST:
            schema = preset.config_model.model_json_schema()
            assert schema.get("properties"), preset.id

    def test_config_json_uses_camel_case(self) -> None:
        """The browser renders these keys as labels and stores them back verbatim."""
        schema = require_preset("loitering").config_model.model_json_schema()
        assert "dwellSeconds" in schema["properties"]
        assert "dwell_seconds" not in schema["properties"]

    def test_defaults_match_schema_spelling(self) -> None:
        for preset in PRESET_LIST:
            described = preset.describe()
            schema_keys = set(described["configJsonSchema"]["properties"])
            assert set(described["defaultConfig"]) <= schema_keys, preset.id


class TestPersonInZone:
    async def test_matches_inside_zone(self) -> None:
        verdict = await require_preset("person_in_zone").interpret(
            context(
                "person_in_zone",
                zones=[DRIVEWAY],
                stage_results=results(detections=[person()]),
            )
        )
        assert verdict.matched is True
        assert verdict.confidence > 0.5
        assert "Person" in verdict.summary

    async def test_ignores_subject_outside_zone(self) -> None:
        outside = person(y1=0.05, y2=0.2)  # feet well above the zone
        verdict = await require_preset("person_in_zone").interpret(
            context(
                "person_in_zone",
                zones=[DRIVEWAY],
                stage_results=results(detections=[outside]),
            )
        )
        assert verdict.matched is False
        assert "outside" in verdict.summary

    async def test_no_zones_means_whole_frame(self) -> None:
        verdict = await require_preset("person_in_zone").interpret(
            context(
                "person_in_zone",
                zones=[],
                stage_results=results(detections=[person(y1=0.05, y2=0.2)]),
            )
        )
        assert verdict.matched is True

    async def test_class_filter_excludes_other_labels(self) -> None:
        car = Detection(label="car", confidence=0.95, box=Box(x1=0.4, y1=0.5, x2=0.5, y2=0.9))
        verdict = await require_preset("person_in_zone").interpret(
            context(
                "person_in_zone",
                config={"classes": ["person"]},
                zones=[DRIVEWAY],
                stage_results=results(detections=[car]),
            )
        )
        assert verdict.matched is False

    async def test_vlm_rejection_overrides_geometry(self) -> None:
        """This is what "Add Context" buys: the user's exception wins."""
        verdict = await require_preset("person_in_zone").interpret(
            context(
                "person_in_zone",
                zones=[DRIVEWAY],
                stage_results=results(
                    detections=[person()],
                    vlm=VlmVerdict(matches=False, confidence=0.9, explanation="Just a courier."),
                ),
            )
        )
        assert verdict.matched is False
        assert verdict.summary == "Just a courier."

    async def test_vlm_explanation_becomes_the_summary(self) -> None:
        verdict = await require_preset("person_in_zone").interpret(
            context(
                "person_in_zone",
                zones=[DRIVEWAY],
                stage_results=results(
                    detections=[person()],
                    vlm=VlmVerdict(
                        matches=True,
                        confidence=0.85,
                        explanation="Someone is climbing the gate.",
                    ),
                ),
            )
        )
        assert verdict.matched is True
        assert verdict.summary == "Someone is climbing the gate."

    async def test_summary_never_names_a_model(self) -> None:
        verdict = await require_preset("person_in_zone").interpret(
            context(
                "person_in_zone",
                zones=[DRIVEWAY],
                stage_results=results(detections=[person()]),
            )
        )
        lowered = verdict.summary.lower()
        for leak in ("yolo", "claude", "gpt", "gemini", "model"):
            assert leak not in lowered


class TestLoitering:
    async def test_first_sighting_starts_the_timer(self) -> None:
        state = InMemoryPresetState()
        verdict = await require_preset("loitering").interpret(
            context(
                "loitering",
                zones=[DRIVEWAY],
                stage_results=results(detections=[person(track_id="7")]),
                state=state,
            )
        )
        assert verdict.matched is False
        # Asks for a faster sample rate so the dwell measurement is not quantised to 3fps.
        assert verdict.request_burst is True

    async def test_matches_once_dwell_elapses(self) -> None:
        state = InMemoryPresetState()
        preset = require_preset("loitering")
        start = 1_758_000_000_000

        first = await preset.interpret(
            context(
                "loitering",
                config={"dwellSeconds": 45},
                zones=[DRIVEWAY],
                stage_results=results(detections=[person(track_id="7")], captured_at_ms=start),
                state=state,
            )
        )
        assert first.matched is False

        later = await preset.interpret(
            context(
                "loitering",
                config={"dwellSeconds": 45},
                zones=[DRIVEWAY],
                stage_results=results(
                    detections=[person(track_id="7")],
                    captured_at_ms=start + 50_000,
                ),
                state=state,
            )
        )
        assert later.matched is True
        assert later.evidence["dwellSeconds"] == 50

    async def test_confidence_grows_with_overshoot(self) -> None:
        """Twice the dwell time is far less ambiguous than only just crossing the line."""
        preset = require_preset("loitering")
        start = 1_758_000_000_000

        async def dwell_for(ms: int) -> float:
            state = InMemoryPresetState()
            await preset.interpret(
                context(
                    "loitering",
                    config={"dwellSeconds": 45},
                    zones=[DRIVEWAY],
                    stage_results=results(detections=[person(track_id="7")], captured_at_ms=start),
                    state=state,
                )
            )
            verdict = await preset.interpret(
                context(
                    "loitering",
                    config={"dwellSeconds": 45},
                    zones=[DRIVEWAY],
                    stage_results=results(
                        detections=[person(track_id="7")], captured_at_ms=start + ms
                    ),
                    state=state,
                )
            )
            return verdict.confidence

        assert await dwell_for(120_000) > await dwell_for(46_000)

    async def test_empty_zone_clears(self) -> None:
        verdict = await require_preset("loitering").interpret(
            context("loitering", zones=[DRIVEWAY], stage_results=results(detections=[]))
        )
        assert verdict.matched is False
        assert verdict.summary == "Zone clear"

    async def test_separate_subjects_track_independently(self) -> None:
        state = InMemoryPresetState()
        preset = require_preset("loitering")
        start = 1_758_000_000_000

        await preset.interpret(
            context(
                "loitering",
                zones=[DRIVEWAY],
                stage_results=results(detections=[person(track_id="7")], captured_at_ms=start),
                state=state,
            )
        )
        # A different person arriving later must not inherit the first one's timer.
        verdict = await preset.interpret(
            context(
                "loitering",
                config={"dwellSeconds": 45},
                zones=[DRIVEWAY],
                stage_results=results(
                    detections=[person(track_id="99")],
                    captured_at_ms=start + 50_000,
                ),
                state=state,
            )
        )
        assert verdict.matched is False

    def test_requires_a_zone(self) -> None:
        """Whole-frame loitering would fire on anyone who stops anywhere in view."""
        assert require_preset("loitering").zone_requirement.value == "REQUIRED"


class TestFallDetected:
    @staticmethod
    def _pose(
        *,
        prone: bool,
        confidence: float = 0.9,
        y2: float = 0.9,
    ) -> Pose:
        if prone:
            # Wide, flat box low in the frame; shoulders and hips side by side.
            box = Box(x1=0.3, y1=0.78, x2=0.7, y2=y2)
            keypoints = [
                Keypoint(name="left_shoulder", x=0.35, y=0.82, confidence=0.9),
                Keypoint(name="right_shoulder", x=0.36, y=0.84, confidence=0.9),
                Keypoint(name="left_hip", x=0.60, y=0.83, confidence=0.9),
                Keypoint(name="right_hip", x=0.61, y=0.85, confidence=0.9),
                Keypoint(name="left_ankle", x=0.68, y=0.86, confidence=0.8),
                Keypoint(name="nose", x=0.32, y=0.81, confidence=0.8),
            ]
        else:
            # Tall, narrow box; shoulders above hips.
            box = Box(x1=0.45, y1=0.45, x2=0.55, y2=y2)
            keypoints = [
                Keypoint(name="left_shoulder", x=0.47, y=0.55, confidence=0.9),
                Keypoint(name="right_shoulder", x=0.53, y=0.55, confidence=0.9),
                Keypoint(name="left_hip", x=0.48, y=0.72, confidence=0.9),
                Keypoint(name="right_hip", x=0.52, y=0.72, confidence=0.9),
                Keypoint(name="left_ankle", x=0.48, y=0.88, confidence=0.8),
                Keypoint(name="nose", x=0.50, y=0.48, confidence=0.8),
            ]
        return Pose(box=box, confidence=confidence, keypoints=keypoints)

    async def test_prone_person_matches(self) -> None:
        verdict = await require_preset("fall_detected").interpret(
            context(
                "fall_detected",
                stage_results=results(poses=[self._pose(prone=True)]),
            )
        )
        assert verdict.matched is True
        assert "ground" in verdict.summary.lower()

    async def test_upright_person_does_not_match(self) -> None:
        verdict = await require_preset("fall_detected").interpret(
            context(
                "fall_detected",
                stage_results=results(poses=[self._pose(prone=False)]),
            )
        )
        assert verdict.matched is False

    async def test_upper_frame_is_hard_gated(self) -> None:
        """A body high in the frame is a reflection or a balcony, not a fall on this floor."""
        high = self._pose(prone=True, y2=0.3)
        verdict = await require_preset("fall_detected").interpret(
            context("fall_detected", stage_results=results(poses=[high]))
        )
        assert verdict.matched is False

    async def test_no_pose_means_no_verdict(self) -> None:
        verdict = await require_preset("fall_detected").interpret(
            context("fall_detected", stage_results=results(poses=[]))
        )
        assert verdict.matched is False
        assert "No person" in verdict.summary

    async def test_evidence_records_which_signals_were_available(self) -> None:
        """Signals are renormalised over what exists, so knowing which ran matters."""
        verdict = await require_preset("fall_detected").interpret(
            context(
                "fall_detected",
                stage_results=results(poses=[self._pose(prone=True)]),
            )
        )
        assert set(verdict.evidence["usedSignals"]) >= {"torsoAngle", "aspectRatio"}

    async def test_context_can_exclude_a_fall(self) -> None:
        verdict = await require_preset("fall_detected").interpret(
            context(
                "fall_detected",
                stage_results=results(
                    poses=[self._pose(prone=True)],
                    vlm=VlmVerdict(
                        matches=False,
                        confidence=0.85,
                        explanation="Maintenance worker kneeling at the gate motor.",
                    ),
                ),
            )
        )
        assert verdict.matched is False

    def test_defaults_favour_recall(self) -> None:
        """A missed fall costs more than a false alarm, so the bar is deliberately low."""
        preset = require_preset("fall_detected")
        assert preset.default_confidence_threshold < 0.5
        assert preset.default_cooldown_seconds <= 60


class TestSupportHelpers:
    def test_vlm_rejection_is_authoritative(self) -> None:
        confidence, rejected = blend_vlm_verdict(
            0.95, VlmVerdict(matches=False, confidence=0.9, explanation="no")
        )
        assert rejected is True
        assert confidence < 0.2

    def test_vlm_confirmation_is_only_weighted(self) -> None:
        """A confident VLM must not manufacture an event from a weak detection."""
        confidence, rejected = blend_vlm_verdict(
            0.1, VlmVerdict(matches=True, confidence=1.0, explanation="yes")
        )
        assert rejected is False
        assert confidence < 0.7

    def test_no_vlm_passes_geometry_through(self) -> None:
        assert blend_vlm_verdict(0.73, None) == (0.73, False)

    def test_subject_key_prefers_tracker_id(self) -> None:
        assert subject_key(person(track_id="42")) == "t:42"

    def test_subject_key_falls_back_to_spatial_grid(self) -> None:
        key = subject_key(person(track_id=None))
        assert key.startswith("g:")
        # Same position must yield the same key, or dwell timers reset every frame.
        assert key == subject_key(person(track_id=None))


class TestPlanBuilding:
    def test_stage3_only_when_context_supplied(self) -> None:
        """Without context, geometry is the answer and a VLM call is pure cost."""
        preset = require_preset("person_in_zone")
        config = preset.parse_config({})

        without = preset.build_plan(config, None)
        with_context = preset.build_plan(config, "ignore couriers")

        assert without.stage3() is None
        assert with_context.stage3() is not None

    def test_stage3_carries_the_zone_cost_gate(self) -> None:
        preset = require_preset("person_in_zone")
        config = preset.parse_config({"minZoneOverlap": 0.35})
        stage3 = preset.build_plan(config, "context").stage3()
        assert stage3 is not None
        assert stage3.require_zone_overlap == 0.35

    def test_fall_detection_requests_pose(self) -> None:
        preset = require_preset("fall_detected")
        plan = preset.build_plan(preset.parse_config({}), None)
        assert plan.stage1() is not None
        assert plan.stage2() is not None

    def test_blank_context_does_not_trigger_stage3(self) -> None:
        preset = require_preset("person_in_zone")
        plan = preset.build_plan(preset.parse_config({}), "   ")
        assert plan.stage3() is None

    def test_plan_never_names_a_model(self) -> None:
        """Presets declare capabilities; the router picks the model."""
        for preset in PRESET_LIST:
            plan = preset.build_plan(preset.parse_config({}), "context")
            for stage in plan.stages:
                assert not hasattr(stage, "model_ref")
                assert stage.capability is not None
