"""Person-down detection for elder care, lone workers, and industrial floors.

Deliberately biased toward recall: a missed fall is far worse than an extra notification, so
the default threshold is low and every alert carries a clip for a human to judge in seconds.
This is an alerting aid, never a medical device.

Three independent signals are combined rather than trusted individually, because each fails
differently — pose keypoints drop out under occlusion, box aspect ratio misreads camera
angles, and vertical position misreads sloped floors.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Annotated, ClassVar

from pydantic import BaseModel, Field

from ..contracts import (
    Detection,
    InferencePlan,
    Pose,
    PresetVerdict,
    Stage1Request,
    Stage2Request,
    Stage3Request,
)
from ..enums import Capability, PresetCategory, ZoneRequirement
from ..geometry import clamp01
from ..schema import CamelModel
from .base import DetectorPreset, PresetContext
from .support import (
    ZoneMatch,
    blend_vlm_verdict,
    body_flatness,
    match_detections_to_zones,
    torso_angle_from_vertical,
)


class FallDetectedConfig(CamelModel):
    #: Torso angle from vertical, in degrees, above which the subject reads as horizontal.
    #: 55 tolerates camera perspective without catching someone merely leaning.
    torso_angle_degrees: Annotated[float, Field(ge=20, le=90)] = 55.0
    #: Box width/height above which the subject occupies a horizontal footprint.
    min_aspect_ratio: Annotated[float, Field(ge=0.5, le=5)] = 1.2
    #: How far down the frame the body must be (0 top, 1 bottom). Filters out upper-frame
    #: artefacts like reflections and people on a balcony.
    ground_proximity: Annotated[float, Field(ge=0, le=1)] = 0.6
    min_detection_confidence: Annotated[float, Field(ge=0, le=1)] = 0.35
    min_zone_overlap: Annotated[float, Field(ge=0, le=1)] = 0.1
    #: Strongly recommended — pose geometry alone over-triggers on crouching.
    use_vlm_context: bool = True


@dataclass(slots=True)
class FallSignals:
    score: float
    torso_angle: float | None
    aspect_ratio: float
    vertical_position: float
    flatness: float | None
    #: Which signals were actually available for this frame.
    used: list[str] = field(default_factory=list)

    def as_evidence(self) -> dict:
        return {
            "score": round(self.score, 4),
            "torsoAngle": None if self.torso_angle is None else round(self.torso_angle, 2),
            "aspectRatio": round(self.aspect_ratio, 3),
            "verticalPosition": round(self.vertical_position, 3),
            "flatness": None if self.flatness is None else round(self.flatness, 3),
            "usedSignals": self.used,
        }


class FallDetectedPreset(DetectorPreset):
    id: ClassVar[str] = "fall_detected"
    label: ClassVar[str] = "Person down / fall detected"
    description: ClassVar[str] = (
        "Alerts when someone appears to have fallen and is lying on the ground. Biased "
        "toward catching real falls, so expect occasional false alarms — every alert "
        "includes a clip so you can judge in seconds."
    )
    category: ClassVar[PresetCategory] = PresetCategory.SAFETY
    capability: ClassVar[Capability] = Capability.VISION_LANGUAGE
    supports_context: ClassVar[bool] = True
    zone_requirement: ClassVar[ZoneRequirement] = ZoneRequirement.OPTIONAL
    config_model: ClassVar[type[BaseModel]] = FallDetectedConfig
    # Low on purpose. See the recall note in the module docstring.
    default_confidence_threshold: ClassVar[float] = 0.45
    default_cooldown_seconds: ClassVar[int] = 60

    def build_plan(
        self,
        config: FallDetectedConfig,
        context_prompt: str | None = None,
    ) -> InferencePlan:
        stages: list = [
            Stage1Request(
                classes=["person"],
                min_confidence=config.min_detection_confidence,
            ),
            Stage2Request(min_confidence=config.min_detection_confidence),
        ]
        if config.use_vlm_context and context_prompt and context_prompt.strip():
            stages.append(
                Stage3Request(
                    prompt=_build_prompt(context_prompt),
                    user_context=context_prompt,
                    # Looser than the other presets: a fallen person's box overlaps a zone
                    # differently from an upright one, and missing a real fall costs more
                    # than a wasted VLM call.
                    require_zone_overlap=config.min_zone_overlap,
                )
            )
        return InferencePlan(stages=stages)

    async def interpret(self, ctx: PresetContext) -> PresetVerdict:
        config = ctx.config
        assert isinstance(config, FallDetectedConfig)

        poses = ctx.results.poses
        if not poses:
            return PresetVerdict(matched=False, confidence=0.0, summary="No person detected")

        # Restrict to zones, if any, using the pose bounding boxes.
        as_detections = [
            Detection(
                label="person",
                confidence=p.confidence,
                box=p.box,
                track_id=p.track_id or str(index),
            )
            for index, p in enumerate(poses)
        ]
        in_zone = match_detections_to_zones(as_detections, ctx.zones, config.min_zone_overlap)
        if not in_zone:
            return PresetVerdict(
                matched=False,
                confidence=0.0,
                summary="Person detected but outside the monitored zone",
            )

        # The synthetic track_id assigned above is what ties a zone match back to its pose.
        match_by_key = {m.detection.track_id: m for m in in_zone}

        best: tuple[Pose, FallSignals, ZoneMatch] | None = None
        for index, pose in enumerate(poses):
            match = match_by_key.get(pose.track_id or str(index))
            if match is None:
                continue  # outside every zone
            signals = _score_fall(pose, config)
            if best is None or signals.score > best[1].score:
                best = (pose, signals, match)

        if best is None or best[1].score <= 0:
            return PresetVerdict(matched=False, confidence=0.0, summary="Everyone upright")

        pose, signals, match = best
        geometric = clamp01(signals.score * pose.confidence)
        confidence, rejected = blend_vlm_verdict(geometric, ctx.results.vlm)

        evidence = {**signals.as_evidence(), "geometric": round(geometric, 4)}

        if rejected:
            return PresetVerdict(
                matched=False,
                confidence=confidence,
                summary=(
                    ctx.results.vlm.explanation
                    if ctx.results.vlm
                    else "Excluded by your added context"
                ),
                evidence=evidence,
            )

        where = f" in {match.zone.name}" if match.zone else ""
        summary = (
            ctx.results.vlm.explanation
            if ctx.results.vlm
            else f"Person appears to be on the ground{where}"
        )

        return PresetVerdict(
            matched=True,
            confidence=confidence,
            summary=summary,
            evidence=evidence,
        )


def _score_fall(pose: Pose, config: FallDetectedConfig) -> FallSignals:
    """Combine the three geometric signals into a 0..1 score.

    Weights are renormalised over whichever signals are available, so a frame with unusable
    keypoints still produces a calibrated score from box geometry alone rather than being
    silently penalised for missing data.
    """
    width = pose.box.width
    height = pose.box.height
    aspect_ratio = 0.0 if height <= 1e-6 else width / height
    vertical_position = pose.box.y2  # bottom edge, 0 = top of frame
    torso_angle = torso_angle_from_vertical(pose)
    flatness = body_flatness(pose)

    parts: list[tuple[float, float, str]] = []  # (weight, value, name)

    if torso_angle is not None:
        half = config.torso_angle_degrees / 2
        span = config.torso_angle_degrees - half
        parts.append((0.45, clamp01((torso_angle - half) / span), "torsoAngle"))

    denominator = (config.min_aspect_ratio - 1) or 0.2
    parts.append((0.30, clamp01((aspect_ratio - 1) / denominator), "aspectRatio"))

    if flatness is not None:
        # >1 means the body spans wider than it is tall in keypoint space.
        parts.append((0.25, clamp01((flatness - 0.8) / 0.7), "flatness"))

    total_weight = sum(w for w, _, _ in parts)
    weighted = 0.0 if total_weight == 0 else sum(w * v for w, v, _ in parts) / total_weight

    # Hard gate, not a weighted term: a body in the upper frame is almost never a fall on
    # this floor, and treating it as a soft signal produced false alarms from reflections
    # and upper-storey windows.
    grounded = vertical_position >= config.ground_proximity

    return FallSignals(
        score=weighted if grounded else 0.0,
        torso_angle=torso_angle,
        aspect_ratio=aspect_ratio,
        vertical_position=vertical_position,
        flatness=flatness,
        used=[name for _, _, name in parts],
    )


def _build_prompt(context: str) -> str:
    return "\n".join(
        [
            "You are reviewing a still frame from a fixed camera. Pose analysis suggests a "
            "person may be lying on the ground.",
            "",
            "Distinguish a genuine fall or collapse from these normal situations:",
            "- kneeling, crouching, or squatting to work",
            "- sitting or lying down deliberately (resting, exercising)",
            "- bending over to pick something up",
            "",
            "The operator gave this additional instruction:",
            f'"""{context.strip()}"""',
            "",
            "When genuinely uncertain, prefer reporting a match — a missed fall is worse "
            "than a false alarm.",
            "",
            'Reply with JSON only: {"matches": boolean, "confidence": 0.0-1.0, '
            '"explanation": "one short sentence"}',
            "Write the explanation for the operator. Do not mention that you are a model.",
        ]
    )
