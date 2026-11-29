"""Executes an InferencePlan against a frame.

Contains no preset logic. It walks the stages a plan lists, applies the plan's own
declarative gates for early exit, and returns raw output. Every judgement about what the
output *means* belongs to the preset's ``interpret()`` in TypeScript.

The gates are the entire economic argument of the product:

  Stage 1 finds nothing          -> stop. No result published at all.
  Stage 2 finds no poses         -> stop before Stage 3.
  Stage 3 zone gate not met      -> stop before spending money.

Each early exit is a VLM call not made. See ARCHITECTURE.md §2.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from visionpilot_core import (
    Capability,
    Detection,
    ModelUsage,
    Pose,
    Stage1Request,
    Stage2Request,
    Stage3Request,
    TriggerBundleEntry,
    VlmVerdict,
    overlaps_any_zone,
)
from visionpilot_core.fewshot import estimate_tokens
from visionpilot_core.telemetry import VLM_CALLS, VLM_LATENCY

from .providers import ProviderError
from .router import ModelRouter

log = logging.getLogger(__name__)

PipelineStage = str


@dataclass
class CascadeOutcome:
    """Raw output for one (frame, trigger) pair."""

    #: False when an early gate stopped us and there is nothing worth publishing.
    publish: bool
    deepest_stage: PipelineStage = "STAGE_0_MOTION"
    detections: list[Detection] | None = None
    poses: list[Pose] | None = None
    vlm: VlmVerdict | None = None
    binding_ids: dict[str, str | None] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    latency_ms: float = 0.0
    #: Model calls this cascade run made itself (Stage 3). Shared Stage 1 and 2 cost is added by
    #: the worker, which owns the batch.
    usage: list[ModelUsage] = field(default_factory=list)


class Cascade:
    """Runs plans. Stateless apart from the router it borrows."""

    def __init__(self, router: ModelRouter) -> None:
        self.router = router

    async def run(
        self,
        trigger: TriggerBundleEntry,
        frame: np.ndarray,
        frame_jpeg: bytes,
        #: Stage 1 output for this frame, if a batch run already produced it. Passing it
        #: in is what lets many triggers on the same frame share one GPU call.
        precomputed_detections: list[Detection] | None = None,
        precomputed_detection_binding: str | None = None,
        precomputed_poses: list[Pose] | None = None,
        precomputed_pose_binding: str | None = None,
        #: False while the org is over a hard VLM quota. Stage 3 is skipped and noted in
        #: ``errors``; the geometry result still publishes, as it does for a provider failure.
        vlm_allowed: bool = True,
    ) -> CascadeOutcome:
        started = time.perf_counter()
        outcome = CascadeOutcome(publish=False)

        stage1 = next((s for s in trigger.plan.stages if isinstance(s, Stage1Request)), None)
        stage2 = next((s for s in trigger.plan.stages if isinstance(s, Stage2Request)), None)
        stage3 = next((s for s in trigger.plan.stages if isinstance(s, Stage3Request)), None)

        # ---------------- Stage 1 ----------------
        if stage1 is not None:
            detections, binding_id = await self._stage1(
                trigger, frame, stage1, precomputed_detections, precomputed_detection_binding
            )
            outcome.detections = detections
            outcome.binding_ids["OBJECT_DETECTION"] = binding_id
            outcome.deepest_stage = "STAGE_1_DETECT"

            if not detections:
                # Nothing of interest. Publishing an empty result would make the API run
                # interpret() only to conclude "no match" — pointless work per frame per
                # trigger, at 3fps across the fleet.
                outcome.latency_ms = (time.perf_counter() - started) * 1000
                return outcome

            outcome.publish = True

        # ---------------- Stage 2 ----------------
        if stage2 is not None:
            poses, binding_id = await self._stage2(
                trigger, frame, stage2, precomputed_poses, precomputed_pose_binding
            )
            outcome.poses = poses
            outcome.binding_ids["POSE_ESTIMATION"] = binding_id
            outcome.deepest_stage = "STAGE_2_SPECIALIST"

            if not poses:
                outcome.latency_ms = (time.perf_counter() - started) * 1000
                return outcome

            outcome.publish = True

        # ---------------- Stage 3 ----------------
        if stage3 is not None and not vlm_allowed:
            outcome.errors.append("Stage 3 skipped: vlm_calls quota reached")
        elif stage3 is not None and self._stage3_gate_open(trigger, stage3, outcome):
            vlm_started = time.perf_counter()
            verdict, binding_id, error = await self._stage3(
                trigger, frame_jpeg, stage3, outcome.usage
            )
            VLM_LATENCY.observe(time.perf_counter() - vlm_started)
            VLM_CALLS.inc(outcome="ok" if verdict is not None else "error")
            outcome.binding_ids["VISION_LANGUAGE"] = binding_id
            if verdict is not None:
                outcome.vlm = verdict
                outcome.deepest_stage = "STAGE_3_VLM"
                outcome.publish = True
            elif error is not None:
                # A failed VLM call must not discard the geometry we already have. The
                # preset can usually still decide, and an unreported intrusion is far
                # worse than one without an explanation.
                outcome.errors.append(error)

        outcome.latency_ms = (time.perf_counter() - started) * 1000
        return outcome

    # ---------------- stages ----------------

    async def _stage1(
        self,
        trigger: TriggerBundleEntry,
        frame: np.ndarray,
        request: Stage1Request,
        precomputed: list[Detection] | None,
        precomputed_binding: str | None,
    ) -> tuple[list[Detection], str | None]:
        if precomputed is not None:
            # A shared batch run used the union of classes and the lowest threshold across
            # triggers, so narrow it to what *this* trigger actually asked for.
            wanted = {c.lower() for c in request.classes}
            return (
                [
                    d
                    for d in precomputed
                    if d.label.lower() in wanted and d.confidence >= request.min_confidence
                ],
                precomputed_binding,
            )

        try:
            resolved = self.router.resolve(Capability.OBJECT_DETECTION, trigger.preset_id)
            batches = await resolved.instance.detect(
                [frame], request.classes, request.min_confidence, resolved.params
            )
            return (batches[0] if batches else []), resolved.binding_id
        except ProviderError as exc:
            log.error("stage 1 failed for trigger %s: %s", trigger.id, exc)
            return [], None

    async def _stage2(
        self,
        trigger: TriggerBundleEntry,
        frame: np.ndarray,
        request: Stage2Request,
        precomputed: list[Pose] | None,
        precomputed_binding: str | None,
    ) -> tuple[list[Pose], str | None]:
        if precomputed is not None:
            return (
                [p for p in precomputed if p.confidence >= request.min_confidence],
                precomputed_binding,
            )

        try:
            resolved = self.router.resolve(Capability.POSE_ESTIMATION, trigger.preset_id)
            batches = await resolved.instance.estimate(
                [frame], request.min_confidence, resolved.params
            )
            return (batches[0] if batches else []), resolved.binding_id
        except ProviderError as exc:
            log.error("stage 2 failed for trigger %s: %s", trigger.id, exc)
            return [], None

    def _stage3_gate_open(
        self,
        trigger: TriggerBundleEntry,
        request: Stage3Request,
        outcome: CascadeOutcome,
    ) -> bool:
        """Apply the plan's declarative zone gate.

        Purely geometric and preset-agnostic: the preset supplied the threshold, this only
        evaluates it. Without the gate, a pedestrian on the pavement outside a monitored
        driveway would buy a VLM call on every sampled frame, all day.
        """
        if request.require_zone_overlap is None:
            return True
        if not trigger.zones:
            return True  # nothing to gate against

        boxes = [d.box for d in (outcome.detections or [])]
        boxes += [p.box for p in (outcome.poses or [])]
        if not boxes:
            return False

        for box in boxes:
            if overlaps_any_zone(box, trigger.zones, request.require_zone_overlap):
                return True

        log.debug(
            "trigger %s: subject present but outside its zones; skipping Stage 3",
            trigger.id,
        )
        return False

    async def _stage3(
        self,
        trigger: TriggerBundleEntry,
        frame_jpeg: bytes,
        request: Stage3Request,
        usage: list[ModelUsage],
    ) -> tuple[VlmVerdict | None, str | None, str | None]:
        try:
            resolved = self.router.resolve(Capability.VISION_LANGUAGE, trigger.preset_id)
        except ProviderError as exc:
            return None, None, f"Stage 3 unavailable: {exc}"

        # A call that was made is billed whether or not it parsed, so record it up front.
        usage.append(
            ModelUsage(
                kind="vlm",
                binding_id=resolved.binding_id,
                cost_micros=call_cost_micros(resolved.params),
            )
        )
        prompt = request.prompt
        if trigger.fewshot_block:
            # Pre-sanitised by the API and delimited as DATA. Appended after the preset's own
            # question so the question is never inside the untrusted section.
            prompt = f"{request.prompt}\n\n{trigger.fewshot_block}"
            tokens = estimate_tokens(trigger.fewshot_block)
            usage.append(
                ModelUsage(
                    kind="fewshot",
                    binding_id=resolved.binding_id,
                    tokens=tokens,
                    cost_micros=token_cost_micros(resolved.params, tokens),
                )
            )
        try:
            verdict = await resolved.instance.judge(frame_jpeg, prompt, resolved.params)
            return verdict, resolved.binding_id, None
        except ProviderError as exc:
            log.warning("stage 3 failed for trigger %s: %s", trigger.id, exc)
            return None, resolved.binding_id, f"Stage 3 failed: {exc}"
        except Exception as exc:  # noqa: BLE001
            log.error("stage 3 raised for trigger %s: %s", trigger.id, exc)
            return None, resolved.binding_id, f"Stage 3 error: {type(exc).__name__}"


def call_cost_micros(params: dict[str, Any]) -> int:
    """Cost of one call in millionths of a dollar, from the binding's ``cost_micros_per_call``."""
    try:
        return max(0, int(params.get("cost_micros_per_call", 0)))
    except (TypeError, ValueError):
        return 0


def token_cost_micros(params: dict[str, Any], tokens: int) -> int:
    """Cost of ``tokens`` prompt tokens, from the binding's ``cost_micros_per_1k_tokens``."""
    try:
        per_1k = max(0, int(params.get("cost_micros_per_1k_tokens", 0)))
    except (TypeError, ValueError):
        return 0
    return (per_1k * max(0, tokens) + 999) // 1000


def union_stage1_request(triggers: list[TriggerBundleEntry]) -> Stage1Request | None:
    """Collapse many triggers' Stage 1 needs into one request.

    Several triggers usually watch the same camera, and running YOLO once per trigger
    would multiply GPU cost by the number of rules. Taking the union of classes and the
    *lowest* confidence floor yields a superset that every trigger can then filter down
    from — which is what ``_stage1`` does with ``precomputed``.
    """
    requests = [s for t in triggers for s in t.plan.stages if isinstance(s, Stage1Request)]
    if not requests:
        return None

    classes: list[str] = []
    for request in requests:
        for label in request.classes:
            if label not in classes:
                classes.append(label)

    return Stage1Request(
        capability=Capability.OBJECT_DETECTION,
        classes=classes,
        min_confidence=min(r.min_confidence for r in requests),
    )


def union_stage2_request(triggers: list[TriggerBundleEntry]) -> Stage2Request | None:
    """Same idea as ``union_stage1_request``, for pose estimation."""
    requests = [s for t in triggers for s in t.plan.stages if isinstance(s, Stage2Request)]
    if not requests:
        return None
    return Stage2Request(
        capability=Capability.POSE_ESTIMATION,
        min_confidence=min(r.min_confidence for r in requests),
    )


def needs_pose(triggers: list[TriggerBundleEntry]) -> bool:
    return any(isinstance(s, Stage2Request) for t in triggers for s in t.plan.stages)


def params_for(resolved_params: dict[str, Any], key: str, default: Any) -> Any:
    return resolved_params.get(key, default)
