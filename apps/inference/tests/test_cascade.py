"""Cascade and router tests with stub providers.

Deliberately runs without torch or ultralytics. What is being tested here is the *economic*
logic — which stages get skipped and why — and that is pure control flow. The stubs count
invocations, which is the only way to actually prove the cost gates work rather than assume it:
every skipped Stage 3 call is money.
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pytest
from visionpilot_core import (
    Box,
    Capability,
    Detection,
    Keypoint,
    ModelRouting,
    Point,
    Pose,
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

#: Lower-middle of the frame, matching the seeded "Driveway" zone.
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


def person_box(x1=0.4, y1=0.5, x2=0.5, y2=0.9) -> Box:
    return Box(x1=x1, y1=y1, x2=x2, y2=y2)


# ---------------------------------------------------------------- stubs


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
    """ModelRouter with resolution short-circuited to fixed instances.

    Keyed by ``Capability`` because that is what the cascade passes — keying by string silently
    resolves nothing and every stage reports "no binding", which is a confusing way to discover
    a test-harness bug.
    """

    def __init__(self, **instances: Any) -> None:  # noqa: ANN401
        self.instances: dict[Capability, Any] = {
            Capability[name.upper()]: value for name, value in instances.items()
        }
        self.resolve_calls: list[tuple[Capability, str]] = []

    def resolve(self, capability: Capability, preset_id: str):  # noqa: ANN201
        self.resolve_calls.append((capability, preset_id))
        instance = self.instances.get(capability)
        if instance is None:
            raise ProviderError(f"no binding for {capability.value}")

        class _Resolved:
            binding_id = f"mb_{capability.value.lower()}"
            provider_name = "STUB"
            model_ref = "stub"
            params: dict[str, Any] = {}

        resolved = _Resolved()
        resolved.instance = instance  # type: ignore[attr-defined]
        return resolved


# ---------------------------------------------------------------- fixtures

S1 = {"stage": "STAGE_1_DETECT", "classes": ["person"], "min_confidence": 0.4}
S2 = {"stage": "STAGE_2_SPECIALIST", "min_confidence": 0.35}


def s3(require_zone_overlap: float | None = None) -> dict:
    payload: dict[str, Any] = {
        "stage": "STAGE_3_VLM",
        "prompt": "Is this a real match?",
        "max_frames": 1,
    }
    if require_zone_overlap is not None:
        payload["require_zone_overlap"] = require_zone_overlap
    return payload


def make_trigger(
    preset_id: str,
    stages: list[dict],
    zones: list[ZoneRef] | None = None,
) -> TriggerBundleEntry:
    return TriggerBundleEntry.model_validate(
        {
            "id": f"trg_{preset_id}",
            "preset_id": preset_id,
            "enabled": True,
            "confidence_threshold": 0.6,
            "cooldown_seconds": 120,
            "context_prompt": None,
            "config": {},
            "schedule": None,
            "zones": [z.model_dump() for z in (zones or [])],
            "plan": {"stages": stages},
        }
    )


# ---------------------------------------------------------------- Stage 1 gate


class TestStage1Gate:
    async def test_no_detection_means_nothing_published(self) -> None:
        """The single most important gate: an empty frame must cost nothing downstream."""
        vlm = StubVlm()
        router = StubRouter(object_detection=StubDetector([]), vision_language=vlm)
        cascade = Cascade(router)

        outcome = await cascade.run(make_trigger("person_in_zone", [S1, s3()]), FRAME, JPEG)

        assert outcome.publish is False
        assert vlm.calls == 0, "Stage 3 must not run when Stage 1 found nothing"

    async def test_detection_publishes(self) -> None:
        detector = StubDetector([Detection(label="person", confidence=0.9, box=person_box())])
        cascade = Cascade(StubRouter(object_detection=detector))

        outcome = await cascade.run(make_trigger("person_in_zone", [S1]), FRAME, JPEG)

        assert outcome.publish is True
        assert outcome.detections is not None and len(outcome.detections) == 1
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
        assert [d.label for d in outcome.detections] == ["person"]
        assert outcome.binding_ids["OBJECT_DETECTION"] == "mb_shared"


# ---------------------------------------------------------------- Stage 2 gate


class TestStage2Gate:
    async def test_no_poses_stops_before_vlm(self) -> None:
        vlm = StubVlm()
        router = StubRouter(
            object_detection=StubDetector(
                [Detection(label="person", confidence=0.9, box=person_box())]
            ),
            pose_estimation=StubPose([]),
            vision_language=vlm,
        )
        cascade = Cascade(router)

        outcome = await cascade.run(make_trigger("fall_detected", [S1, S2, s3()]), FRAME, JPEG)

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
            object_detection=StubDetector(
                [Detection(label="person", confidence=0.9, box=person_box())]
            ),
            pose_estimation=StubPose([pose]),
            vision_language=vlm,
        )
        cascade = Cascade(router)

        outcome = await cascade.run(make_trigger("fall_detected", [S1, S2, s3()]), FRAME, JPEG)

        assert outcome.deepest_stage == "STAGE_3_VLM"
        assert outcome.vlm is not None and outcome.vlm.confidence == 0.77
        assert vlm.calls == 1
        assert outcome.binding_ids["VISION_LANGUAGE"] == "mb_vision_language"


# ---------------------------------------------------------------- Stage 3 money gate


class TestStage3ZoneGate:
    async def test_subject_inside_zone_runs_vlm(self) -> None:
        vlm = StubVlm()
        # Feet at y=0.9, x=0.45 -> inside the driveway polygon.
        router = StubRouter(
            object_detection=StubDetector(
                [Detection(label="person", confidence=0.9, box=person_box())]
            ),
            vision_language=vlm,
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
        """A pedestrian on the pavement must not cost a VLM call on every sampled frame."""
        vlm = StubVlm()
        outside = Detection(
            label="person", confidence=0.9, box=Box(x1=0.4, y1=0.05, x2=0.5, y2=0.2)
        )
        cascade = Cascade(StubRouter(object_detection=StubDetector([outside]), vision_language=vlm))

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
        cascade = Cascade(StubRouter(object_detection=StubDetector([outside]), vision_language=vlm))

        await cascade.run(make_trigger("person_in_zone", [S1, s3()], zones=[DRIVEWAY]), FRAME, JPEG)

        assert vlm.calls == 1, "no require_zone_overlap means no gate"

    async def test_gate_ignored_when_no_zones(self) -> None:
        """A whole-frame trigger has nothing to gate against, so the gate must not block."""
        vlm = StubVlm()
        cascade = Cascade(
            StubRouter(
                object_detection=StubDetector(
                    [Detection(label="person", confidence=0.9, box=person_box())]
                ),
                vision_language=vlm,
            )
        )

        await cascade.run(make_trigger("person_in_zone", [S1, s3(0.5)], zones=[]), FRAME, JPEG)

        assert vlm.calls == 1


# ---------------------------------------------------------------- resilience


class TestResilience:
    async def test_vlm_failure_keeps_geometry(self) -> None:
        """A provider outage must degrade the result, not discard the detection."""
        cascade = Cascade(
            StubRouter(
                object_detection=StubDetector(
                    [Detection(label="person", confidence=0.9, box=person_box())]
                ),
                vision_language=StubVlm(fail=True),
            )
        )

        outcome = await cascade.run(make_trigger("person_in_zone", [S1, s3()]), FRAME, JPEG)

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
        cascade = Cascade(
            StubRouter(
                object_detection=StubDetector(
                    [Detection(label="person", confidence=0.9, box=person_box())]
                )
            )
        )

        outcome = await cascade.run(make_trigger("person_in_zone", [S1, s3()]), FRAME, JPEG)

        assert outcome.publish is True
        assert outcome.errors and "unavailable" in outcome.errors[0]


# ---------------------------------------------------------------- batching helpers


class TestBatchUnion:
    def test_union_takes_superset_and_lowest_floor(self) -> None:
        """Union must be a superset, or a trigger silently loses detections."""
        triggers = [
            make_trigger("a", [{**S1, "classes": ["person"], "min_confidence": 0.5}]),
            make_trigger("b", [{**S1, "classes": ["car", "truck"], "min_confidence": 0.3}]),
        ]
        union = union_stage1_request(triggers)

        assert union is not None
        assert set(union.classes) == {"person", "car", "truck"}
        assert union.min_confidence == 0.3, "lowest floor, else the 0.3 trigger loses hits"

    def test_union_none_when_no_stage1(self) -> None:
        assert union_stage1_request([make_trigger("a", [])]) is None

    def test_union_stage2(self) -> None:
        triggers = [
            make_trigger("a", [S1, {**S2, "min_confidence": 0.5}]),
            make_trigger("b", [S1, {**S2, "min_confidence": 0.2}]),
        ]
        union = union_stage2_request(triggers)
        assert union is not None and union.min_confidence == 0.2

    def test_needs_pose(self) -> None:
        assert needs_pose([make_trigger("a", [S1, S2])]) is True
        assert needs_pose([make_trigger("a", [S1])]) is False


# ---------------------------------------------------------------- VLM parsing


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
        assert extract_verdict('{"matches": true, "confidence": 0.5}').explanation

    def test_unparseable_raises(self) -> None:
        with pytest.raises(ProviderError):
            extract_verdict("I cannot determine that from this image.")

    def test_missing_matches_key_raises(self) -> None:
        with pytest.raises(ProviderError):
            extract_verdict('{"confidence": 0.9, "explanation": "hmm"}')


# ---------------------------------------------------------------- router resolution


class TestModelRouterResolution:
    @staticmethod
    def _routing() -> ModelRouting:
        return ModelRouting.model_validate(
            {
                "revision": 1,
                "entries": [
                    {
                        "binding_id": "mb_default_vlm",
                        "preset_id": None,
                        "capability": "VISION_LANGUAGE",
                        "provider": "VLM_ANTHROPIC",
                        "model_ref": "general-model",
                        "params": {},
                    },
                    {
                        "binding_id": "mb_fall_vlm",
                        "preset_id": "fall_detected",
                        "capability": "VISION_LANGUAGE",
                        "provider": "VLM_ANTHROPIC",
                        "model_ref": "fall-tuned-model",
                        "params": {"confidenceFloor": 0.45},
                    },
                ],
            }
        )

    def test_preset_override_beats_default(self) -> None:
        """Lets an admin promote a fine-tuned checkpoint for one preset only."""
        routing = self._routing()

        fall = routing.resolve(Capability.VISION_LANGUAGE, "fall_detected")
        other = routing.resolve(Capability.VISION_LANGUAGE, "person_in_zone")

        assert fall is not None and fall.model_ref == "fall-tuned-model"
        assert other is not None and other.model_ref == "general-model"

    def test_unbound_capability_returns_none(self) -> None:
        assert self._routing().resolve(Capability.POSE_ESTIMATION, "fall_detected") is None

    def test_router_delegates_to_routing_table(self) -> None:
        router = ModelRouter.__new__(ModelRouter)
        router._routing = self._routing()  # type: ignore[attr-defined]
        router._instances = {}  # type: ignore[attr-defined]

        entry = router._find(Capability.VISION_LANGUAGE, "fall_detected")
        assert entry is not None and entry.binding_id == "mb_fall_vlm"


class PromptCapturingVlm(StubVlm):
    def __init__(self) -> None:
        super().__init__()
        self.prompts: list[str] = []

    async def judge(self, frame_jpeg, prompt, params):  # noqa: ANN001
        self.prompts.append(prompt)
        return await super().judge(frame_jpeg, prompt, params)


class TestFewshotPrompt:
    async def test_block_is_appended_after_the_question_and_metered(self) -> None:
        from visionpilot_core.fewshot import estimate_tokens, render_block

        block = render_block("Gate", [("confirmed", "courier at door")])
        assert block is not None
        trigger = make_trigger("person_in_zone", [S1, s3()])
        trigger = trigger.model_copy(update={"fewshot_block": block})
        vlm = PromptCapturingVlm()
        detector = StubDetector([Detection(label="person", confidence=0.9, box=person_box())])
        cascade = Cascade(StubRouter(object_detection=detector, vision_language=vlm))

        outcome = await cascade.run(trigger, FRAME, JPEG)

        prompt = vlm.prompts[0]
        assert prompt.startswith("Is this a real match?")
        assert prompt.endswith(block)
        fewshot = [u for u in outcome.usage if u.kind == "fewshot"]
        assert len(fewshot) == 1 and fewshot[0].tokens == estimate_tokens(block)

    async def test_no_block_means_unchanged_prompt_and_no_extra_usage(self) -> None:
        vlm = PromptCapturingVlm()
        detector = StubDetector([Detection(label="person", confidence=0.9, box=person_box())])
        cascade = Cascade(StubRouter(object_detection=detector, vision_language=vlm))

        outcome = await cascade.run(make_trigger("person_in_zone", [S1, s3()]), FRAME, JPEG)

        assert vlm.prompts == ["Is this a real match?"]
        assert all(u.kind != "fewshot" for u in outcome.usage)

    def test_token_cost_from_binding_param(self) -> None:
        from visionpilot_inference.cascade import token_cost_micros

        assert token_cost_micros({"cost_micros_per_1k_tokens": 500}, 1000) == 500
        assert token_cost_micros({}, 1000) == 0
        assert token_cost_micros({"cost_micros_per_1k_tokens": "x"}, 10) == 0
