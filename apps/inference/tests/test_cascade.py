"""Cascade and router tests with stub providers.

Deliberately runs without torch or ultralytics. What is being tested here is the
*economic* logic — which stages get skipped and why — and that is pure control flow. Stub
providers also let us count invocations, which is the only way to actually prove the cost
gates work rather than assuming they do.
"""

from __future__ import annotations

import json
from typing import Any

import numpy as np
import pytest
from visionpilot_contracts import (
    Box,
    Detection,
    Keypoint,
    ModelRouting,
    Point,
    Pose,
    Stage1Request,
    Stage2Request,
    Stage3Request,
    TriggerBundleEntry,
    VlmVerdict,
    ZoneRef,
)

from visionpilot_inference.cascade import (
    Cascade,
    needs_pose,
    union_stage1_request,
    union_stage2_request,
)
from visionpilot_inference.providers import ProviderError, extract_verdict
from visionpilot_inference.router import ModelRouter

FRAME = np.zeros((720, 1280, 3), dtype=np.uint8)
JPEG = b"\xff\xd8fake\xff\xd9"

# A zone covering the lower-middle of the frame, same shape as the seeded "Driveway".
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


# ---------------- stubs ----------------


class StubDetector:
    def __init__(self, detections: list[Detection]) -> None:
        self.detections = detections
        self.calls = 0

    async def detect(self, frames, classes, min_confidence, params):  # noqa: ANN001
        self.calls += 1
        return [list(self.detections) for _ in frames]


class StubPose:
    def __init__(self, poses: list[Pose]) -> None:
        self.poses = poses
        self.calls = 0

    async def estimate(self, frames, min_confidence, params):  # noqa: ANN001
        self.calls += 1
        return [list(self.poses) for _ in frames]


class StubVlm:
    def __init__(self, verdict: VlmVerdict | None = None, fail: bool = False) -> None:
        self.verdict = verdict or VlmVerdict(
            matches=True, confidence=0.8, explanation="Looks like a match."
        )
        self.fail = fail
        self.calls = 0

    async def judge(self, frame_jpeg, prompt, params):  # noqa: ANN001
        self.calls += 1
        if self.fail:
            raise ProviderError("provider exploded")
        return self.verdict


class StubRouter(ModelRouter):
    """ModelRouter with resolution short-circuited to fixed instances."""

    def __init__(self, **instances: Any) -> None:  # noqa: ANN401
        self.instances = instances
        self.resolve_calls: list[tuple[str, str]] = []

    def resolve(self, capability, preset_id):  # noqa: ANN001
        self.resolve_calls.append((capability, preset_id))
        instance = self.instances.get(capability)
        if instance is None:
            raise ProviderError(f"no binding for {capability}")

        class _Resolved:
            binding_id = f"mb_{capability.lower()}"
            provider_name = "STUB"
            model_ref = "stub"
            params: dict[str, Any] = {}

        resolved = _Resolved()
        resolved.instance = instance  # type: ignore[attr-defined]
        return resolved


# ---------------- fixtures ----------------


def person_box(x1=0.4, y1=0.5, x2=0.5, y2=0.9) -> Box:
    return Box(x1=x1, y1=y1, x2=x2, y2=y2)


def make_trigger(
    preset_id: str,
    stages: list,
    zones: list[ZoneRef] | None = None,
) -> TriggerBundleEntry:
    return TriggerBundleEntry(
        id=f"trg_{preset_id}",
        presetId=preset_id,
        enabled=True,
        confidenceThreshold=0.6,
        cooldownSeconds=120,
        contextPrompt=None,
        config={},
        schedule=None,
        zones=zones or [],
        plan={"stages": stages},
    )


S1 = {
    "stage": "STAGE_1_DETECT",
    "capability": "OBJECT_DETECTION",
    "classes": ["person"],
    "minConfidence": 0.4,
}
S2 = {
    "stage": "STAGE_2_SPECIALIST",
    "capability": "POSE_ESTIMATION",
    "minConfidence": 0.35,
}


def s3(require_zone_overlap: float | None = None) -> dict:
    payload: dict[str, Any] = {
        "stage": "STAGE_3_VLM",
        "capability": "VISION_LANGUAGE",
        "prompt": "Is this a real match?",
        "maxFrames": 1,
    }
    if require_zone_overlap is not None:
        payload["requireZoneOverlap"] = require_zone_overlap
    return payload


# ---------------- Stage 1 gate ----------------


class TestStage1Gate:
    async def test_no_detection_means_nothing_published(self) -> None:
        """The single most important gate: an empty frame must cost nothing downstream."""
        vlm = StubVlm()
        router = StubRouter(OBJECT_DETECTION=StubDetector([]), VISION_LANGUAGE=vlm)
        cascade = Cascade(router)

        outcome = await cascade.run(
            make_trigger("person_in_zone", [S1, s3()]), FRAME, JPEG
        )

        assert outcome.publish is False
        assert outcome.deepest_stage == "STAGE_1_DETECT"
        assert vlm.calls == 0, "Stage 3 must not run when Stage 1 found nothing"

    async def test_detection_publishes(self) -> None:
        detector = StubDetector(
            [Detection(label="person", confidence=0.9, box=person_box())]
        )
        router = StubRouter(OBJECT_DETECTION=detector)
        cascade = Cascade(router)

        outcome = await cascade.run(make_trigger("person_in_zone", [S1]), FRAME, JPEG)

        assert outcome.publish is True
        assert outcome.detections is not None
        assert len(outcome.detections) == 1
        assert outcome.binding_ids["OBJECT_DETECTION"] == "mb_object_detection"

    async def test_precomputed_is_filtered_per_trigger(self) -> None:
        """A shared batch returns a superset; each trigger must narrow it itself."""
        shared = [
            Detection(label="person", confidence=0.9, box=person_box()),
            Detection(label="car", confidence=0.8, box=person_box()),
            Detection(label="person", confidence=0.2, box=person_box()),  # below floor
        ]
        cascade = Cascade(StubRouter())

        outcome = await cascade.run(
            make_trigger("person_in_zone", [S1]),
            FRAME,
            JPEG,
            precomputed_detections=shared,
            precomputed_detection_binding="mb_shared",
        )

        assert outcome.detections is not None
        labels = [d.label for d in outcome.detections]
        assert labels == ["person"], "car and the low-confidence person must be dropped"
        assert outcome.binding_ids["OBJECT_DETECTION"] == "mb_shared"


# ---------------- Stage 2 gate ----------------


class TestStage2Gate:
    async def test_no_poses_stops_before_vlm(self) -> None:
        vlm = StubVlm()
        router = StubRouter(
            OBJECT_DETECTION=StubDetector(
                [Detection(label="person", confidence=0.9, box=person_box())]
            ),
            POSE_ESTIMATION=StubPose([]),
            VISION_LANGUAGE=vlm,
        )
        cascade = Cascade(router)

        outcome = await cascade.run(
            make_trigger("fall_detected", [S1, S2, s3()]), FRAME, JPEG
        )

        assert outcome.deepest_stage == "STAGE_2_SPECIALIST"
        assert vlm.calls == 0, "no pose means no basis for a fall question"
        # Still published: Stage 1 found a person, which the preset may care about.
        assert outcome.publish is True

    async def test_full_three_stage_run(self) -> None:
        pose = Pose(
            box=person_box(),
            confidence=0.88,
            keypoints=[
                Keypoint(name="left_shoulder", x=0.42, y=0.6, confidence=0.9),
                Keypoint(name="right_hip", x=0.48, y=0.62, confidence=0.9),
            ],
        )
        vlm = StubVlm(
            VlmVerdict(matches=True, confidence=0.77, explanation="Person on the ground.")
        )
        router = StubRouter(
            OBJECT_DETECTION=StubDetector(
                [Detection(label="person", confidence=0.9, box=person_box())]
            ),
            POSE_ESTIMATION=StubPose([pose]),
            VISION_LANGUAGE=vlm,
        )
        cascade = Cascade(router)

        outcome = await cascade.run(
            make_trigger("fall_detected", [S1, S2, s3()]), FRAME, JPEG
        )

        assert outcome.deepest_stage == "STAGE_3_VLM"
        assert outcome.vlm is not None and outcome.vlm.confidence == 0.77
        assert vlm.calls == 1
        assert outcome.binding_ids["VISION_LANGUAGE"] == "mb_vision_language"


# ---------------- Stage 3 zone gate (the money gate) ----------------


class TestStage3ZoneGate:
    async def test_subject_inside_zone_runs_vlm(self) -> None:
        vlm = StubVlm()
        # Feet at y=0.9, x=0.45 -> inside the driveway polygon.
        router = StubRouter(
            OBJECT_DETECTION=StubDetector(
                [Detection(label="person", confidence=0.9, box=person_box())]
            ),
            VISION_LANGUAGE=vlm,
        )
        cascade = Cascade(router)

        outcome = await cascade.run(
            make_trigger("person_in_zone", [S1, s3(0.2)], zones=[DRIVEWAY]),
            FRAME,
            JPEG,
        )

        assert vlm.calls == 1
        assert outcome.vlm is not None

    async def test_subject_outside_zone_skips_vlm(self) -> None:
        """A pedestrian on the pavement must not cost a VLM call on every frame."""
        vlm = StubVlm()
        # Feet at y=0.2 -> well above the zone, which starts at y=0.45.
        outside = Detection(
            label="person", confidence=0.9, box=Box(x1=0.4, y1=0.05, x2=0.5, y2=0.2)
        )
        router = StubRouter(
            OBJECT_DETECTION=StubDetector([outside]), VISION_LANGUAGE=vlm
        )
        cascade = Cascade(router)

        outcome = await cascade.run(
            make_trigger("person_in_zone", [S1, s3(0.2)], zones=[DRIVEWAY]),
            FRAME,
            JPEG,
        )

        assert vlm.calls == 0, "zone gate must prevent the call"
        # Still published — the preset decides what "outside the zone" means.
        assert outcome.publish is True
        assert outcome.deepest_stage == "STAGE_1_DETECT"

    async def test_no_gate_always_runs(self) -> None:
        vlm = StubVlm()
        outside = Detection(
            label="person", confidence=0.9, box=Box(x1=0.4, y1=0.05, x2=0.5, y2=0.2)
        )
        router = StubRouter(
            OBJECT_DETECTION=StubDetector([outside]), VISION_LANGUAGE=vlm
        )
        cascade = Cascade(router)

        await cascade.run(
            make_trigger("person_in_zone", [S1, s3(None)], zones=[DRIVEWAY]),
            FRAME,
            JPEG,
        )

        assert vlm.calls == 1, "no requireZoneOverlap means no gate"

    async def test_gate_ignored_when_no_zones(self) -> None:
        """A whole-frame trigger has nothing to gate against, so the gate must not block."""
        vlm = StubVlm()
        router = StubRouter(
            OBJECT_DETECTION=StubDetector(
                [Detection(label="person", confidence=0.9, box=person_box())]
            ),
            VISION_LANGUAGE=vlm,
        )
        cascade = Cascade(router)

        await cascade.run(
            make_trigger("person_in_zone", [S1, s3(0.5)], zones=[]), FRAME, JPEG
        )

        assert vlm.calls == 1


# ---------------- resilience ----------------


class TestResilience:
    async def test_vlm_failure_keeps_geometry(self) -> None:
        """A provider outage must degrade the result, not discard the detection."""
        router = StubRouter(
            OBJECT_DETECTION=StubDetector(
                [Detection(label="person", confidence=0.9, box=person_box())]
            ),
            VISION_LANGUAGE=StubVlm(fail=True),
        )
        cascade = Cascade(router)

        outcome = await cascade.run(
            make_trigger("person_in_zone", [S1, s3()]), FRAME, JPEG
        )

        assert outcome.publish is True
        assert outcome.detections is not None and len(outcome.detections) == 1
        assert outcome.vlm is None
        assert outcome.errors and "Stage 3 failed" in outcome.errors[0]

    async def test_unbound_capability_does_not_crash(self) -> None:
        cascade = Cascade(StubRouter())  # nothing bound at all

        outcome = await cascade.run(make_trigger("person_in_zone", [S1]), FRAME, JPEG)

        assert outcome.publish is False
        assert outcome.detections == []

    async def test_unbound_vlm_records_error(self) -> None:
        router = StubRouter(
            OBJECT_DETECTION=StubDetector(
                [Detection(label="person", confidence=0.9, box=person_box())]
            )
        )
        cascade = Cascade(router)

        outcome = await cascade.run(
            make_trigger("person_in_zone", [S1, s3()]), FRAME, JPEG
        )

        assert outcome.publish is True
        assert outcome.errors and "unavailable" in outcome.errors[0]


# ---------------- batching helpers ----------------


class TestBatchUnion:
    def test_union_takes_superset_and_lowest_floor(self) -> None:
        """Union must be a superset, or a trigger would silently lose detections."""
        triggers = [
            make_trigger("a", [{**S1, "classes": ["person"], "minConfidence": 0.5}]),
            make_trigger("b", [{**S1, "classes": ["car", "truck"], "minConfidence": 0.3}]),
        ]
        union = union_stage1_request(triggers)

        assert union is not None
        assert set(union.classes) == {"person", "car", "truck"}
        assert union.minConfidence == 0.3, "lowest floor, else the 0.3 trigger loses hits"

    def test_union_none_when_no_stage1(self) -> None:
        assert union_stage1_request([make_trigger("a", [])]) is None

    def test_union_stage2(self) -> None:
        triggers = [
            make_trigger("a", [S1, {**S2, "minConfidence": 0.5}]),
            make_trigger("b", [S1, {**S2, "minConfidence": 0.2}]),
        ]
        union = union_stage2_request(triggers)
        assert union is not None and union.minConfidence == 0.2

    def test_needs_pose(self) -> None:
        assert needs_pose([make_trigger("a", [S1, S2])]) is True
        assert needs_pose([make_trigger("a", [S1])]) is False


# ---------------- VLM response parsing ----------------


class TestExtractVerdict:
    def test_clean_json(self) -> None:
        verdict = extract_verdict(
            '{"matches": true, "confidence": 0.9, "explanation": "Person at the gate."}'
        )
        assert verdict.matches is True
        assert verdict.confidence == 0.9

    def test_fenced_json(self) -> None:
        verdict = extract_verdict(
            'Here is my analysis:\n```json\n{"matches": false, "confidence": 0.7, '
            '"explanation": "Just a delivery courier."}\n```'
        )
        assert verdict.matches is False
        assert "courier" in verdict.explanation

    def test_json_embedded_in_prose(self) -> None:
        verdict = extract_verdict(
            'Looking at the frame: {"matches": true, "confidence": 0.6, '
            '"explanation": "Someone is lying down."} Hope that helps!'
        )
        assert verdict.matches is True

    def test_confidence_clamped(self) -> None:
        """Models sometimes emit 1.2 or a percentage; clamp rather than discard the call."""
        assert extract_verdict('{"matches": true, "confidence": 1.7}').confidence == 1.0
        assert extract_verdict('{"matches": true, "confidence": -3}').confidence == 0.0

    def test_missing_explanation_gets_fallback(self) -> None:
        verdict = extract_verdict('{"matches": true, "confidence": 0.5}')
        assert verdict.explanation

    def test_unparseable_raises(self) -> None:
        with pytest.raises(ProviderError):
            extract_verdict("I cannot determine that from this image.")

    def test_missing_matches_key_raises(self) -> None:
        with pytest.raises(ProviderError):
            extract_verdict('{"confidence": 0.9, "explanation": "hmm"}')


# ---------------- router resolution ----------------


class TestModelRouterResolution:
    @staticmethod
    def _routing() -> str:
        return json.dumps(
            {
                "v": 1,
                "revision": 1,
                "entries": [
                    {
                        "bindingId": "mb_default_vlm",
                        "presetId": None,
                        "capability": "VISION_LANGUAGE",
                        "provider": "VLM_ANTHROPIC",
                        "modelRef": "general-model",
                        "params": {},
                    },
                    {
                        "bindingId": "mb_fall_vlm",
                        "presetId": "fall_detected",
                        "capability": "VISION_LANGUAGE",
                        "provider": "VLM_ANTHROPIC",
                        "modelRef": "fall-tuned-model",
                        "params": {"confidenceFloor": 0.45},
                    },
                ],
            }
        )

    def test_preset_override_beats_default(self) -> None:
        routing = ModelRouting.model_validate_json(self._routing())
        router = ModelRouter.__new__(ModelRouter)
        router._routing = routing  # type: ignore[attr-defined]
        router._instances = {}  # type: ignore[attr-defined]

        fall = router._find("VISION_LANGUAGE", "fall_detected")
        other = router._find("VISION_LANGUAGE", "person_in_zone")

        assert fall is not None and fall.modelRef == "fall-tuned-model"
        assert other is not None and other.modelRef == "general-model"

    def test_unbound_capability_returns_none(self) -> None:
        routing = ModelRouting.model_validate_json(self._routing())
        router = ModelRouter.__new__(ModelRouter)
        router._routing = routing  # type: ignore[attr-defined]
        router._instances = {}  # type: ignore[attr-defined]

        assert router._find("POSE_ESTIMATION", "fall_detected") is None
