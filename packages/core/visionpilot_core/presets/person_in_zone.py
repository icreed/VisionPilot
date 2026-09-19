"""Something entered somewhere it should not be.

The workhorse preset. Almost always paired with a schedule — "person in the yard" is noise
at midday and an incident at 3am.
"""

from __future__ import annotations

from typing import Annotated, ClassVar

from pydantic import BaseModel, Field

from ..contracts import (
    InferencePlan,
    PresetVerdict,
    Stage1Request,
    Stage3Request,
)
from ..enums import Capability, PresetCategory, ZoneRequirement
from ..geometry import clamp01
from ..schema import CamelModel
from .base import DetectorPreset, PresetContext
from .support import (
    blend_vlm_verdict,
    capitalise,
    filter_by_class,
    match_detections_to_zones,
)


class PersonInZoneConfig(CamelModel):
    #: COCO classes that count. Vehicles and animals are common additions.
    classes: list[str] = Field(
        default_factory=lambda: ["person"],
        min_length=1,
        description="Which kinds of subject to watch for.",
    )
    #: Stage 1 floor. Below this a detection is not considered at all.
    min_detection_confidence: Annotated[float, Field(ge=0, le=1)] = 0.4
    #: Fraction of the box that must fall inside the zone.
    min_zone_overlap: Annotated[float, Field(ge=0, le=1)] = 0.2
    #: Escalate to Stage 3 so the "Add Context" text is actually applied.
    use_vlm_context: bool = True


class PersonInZonePreset(DetectorPreset):
    id: ClassVar[str] = "person_in_zone"
    label: ClassVar[str] = "Person or vehicle in a zone"
    description: ClassVar[str] = (
        "Alerts when a person (or another selected class) enters a zone you draw on the "
        "camera view. Pair it with a schedule for after-hours monitoring."
    )
    category: ClassVar[PresetCategory] = PresetCategory.INTRUSION
    capability: ClassVar[Capability] = Capability.VISION_LANGUAGE
    supports_context: ClassVar[bool] = True
    zone_requirement: ClassVar[ZoneRequirement] = ZoneRequirement.OPTIONAL
    config_model: ClassVar[type[BaseModel]] = PersonInZoneConfig
    default_confidence_threshold: ClassVar[float] = 0.6
    default_cooldown_seconds: ClassVar[int] = 180

    def build_plan(
        self,
        config: PersonInZoneConfig,
        context_prompt: str | None = None,
    ) -> InferencePlan:
        stages: list = [
            Stage1Request(
                classes=list(config.classes),
                min_confidence=config.min_detection_confidence,
            )
        ]

        # Stage 3 runs only when the user actually supplied context. Without it the geometry
        # alone is the answer, and a VLM call would be pure cost.
        if config.use_vlm_context and context_prompt and context_prompt.strip():
            stages.append(
                Stage3Request(
                    prompt=_build_prompt(config, context_prompt),
                    user_context=context_prompt,
                    # Don't pay for a VLM call on someone walking past outside the zone.
                    require_zone_overlap=config.min_zone_overlap,
                )
            )

        return InferencePlan(stages=stages)

    async def interpret(self, ctx: PresetContext) -> PresetVerdict:
        config = ctx.config
        assert isinstance(config, PersonInZoneConfig)

        candidates = filter_by_class(
            ctx.results.detections,
            config.classes,
            config.min_detection_confidence,
        )
        if not candidates:
            return PresetVerdict(matched=False, confidence=0.0, summary="No subject detected")

        in_zone = match_detections_to_zones(candidates, ctx.zones, config.min_zone_overlap)
        if not in_zone:
            return PresetVerdict(
                matched=False,
                confidence=0.0,
                summary="Subject detected but outside the monitored zone",
            )

        # Strongest detection drives confidence; a crowd should not dilute a clear hit.
        strongest = max(in_zone, key=lambda m: m.detection.confidence)

        # Deep overlap is mild corroboration that this is a genuine entry rather than
        # something merely clipping the zone edge.
        geometric = clamp01(strongest.detection.confidence * (0.85 + 0.15 * strongest.overlap))
        confidence, rejected = blend_vlm_verdict(geometric, ctx.results.vlm)

        evidence = {
            "geometric": round(geometric, 4),
            "zoneId": strongest.zone.id if strongest.zone else None,
            "overlap": round(strongest.overlap, 4),
            "subjectCount": len(in_zone),
        }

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

        where = f" in {strongest.zone.name}" if strongest.zone else ""
        others = f" ({len(in_zone)} subjects in view)" if len(in_zone) > 1 else ""
        summary = (
            ctx.results.vlm.explanation
            if ctx.results.vlm
            else f"{capitalise(strongest.detection.label)} detected{where}{others}"
        )

        return PresetVerdict(
            matched=True,
            confidence=confidence,
            summary=summary,
            evidence=evidence,
        )


def _build_prompt(config: PersonInZoneConfig, context: str) -> str:
    return "\n".join(
        [
            "You are reviewing a single still frame from a fixed security camera.",
            f"A {' or '.join(config.classes)} has been detected inside the monitored zone.",
            "",
            "The operator gave this additional instruction about what they care about:",
            f'"""{context.strip()}"""',
            "",
            "Decide whether this frame is a genuine match the operator would want to be "
            "alerted about.",
            "If the operator described an exception and this frame fits that exception, it "
            "is NOT a match.",
            "",
            'Reply with JSON only: {"matches": boolean, "confidence": 0.0-1.0, '
            '"explanation": "one short sentence"}',
            "Write the explanation for the operator. Do not mention that you are a model.",
        ]
    )
