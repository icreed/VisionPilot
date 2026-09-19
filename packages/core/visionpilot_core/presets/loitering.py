"""Dwell-time detection: presence alone is not interesting, *persistence* is.

The first preset that needs memory across frames. Timers live in Redis keyed by
(trigger, subject) with a TTL longer than the dwell window, so a brief occlusion does not
reset the clock but a genuinely later visit starts a fresh one.
"""

from __future__ import annotations

from typing import Annotated, ClassVar

from pydantic import BaseModel, Field

from ..constants import RedisKeys
from ..contracts import InferencePlan, PresetVerdict, Stage1Request, Stage3Request
from ..enums import Capability, PresetCategory, ZoneRequirement
from ..geometry import clamp01
from ..schema import CamelModel
from .base import DetectorPreset, PresetContext
from .support import (
    blend_vlm_verdict,
    capitalise,
    filter_by_class,
    match_detections_to_zones,
    subject_key,
)


class LoiteringConfig(CamelModel):
    #: How long a subject must persist before this counts as loitering.
    dwell_seconds: Annotated[int, Field(ge=5, le=3600)] = 45
    classes: list[str] = Field(default_factory=lambda: ["person"], min_length=1)
    min_detection_confidence: Annotated[float, Field(ge=0, le=1)] = 0.4
    min_zone_overlap: Annotated[float, Field(ge=0, le=1)] = 0.2
    use_vlm_context: bool = True


class LoiteringPreset(DetectorPreset):
    id: ClassVar[str] = "loitering"
    label: ClassVar[str] = "Loitering / lingering"
    description: ClassVar[str] = (
        "Alerts when someone stays in a zone longer than a dwell time you set. Good for "
        "entrances, ATMs, and restricted perimeters where brief passage is normal but "
        "lingering is not."
    )
    category: ClassVar[PresetCategory] = PresetCategory.INTRUSION
    capability: ClassVar[Capability] = Capability.VISION_LANGUAGE
    supports_context: ClassVar[bool] = True
    # A whole-frame loitering rule would fire on anyone who stops anywhere in view.
    zone_requirement: ClassVar[ZoneRequirement] = ZoneRequirement.REQUIRED
    config_model: ClassVar[type[BaseModel]] = LoiteringConfig
    default_confidence_threshold: ClassVar[float] = 0.55
    default_cooldown_seconds: ClassVar[int] = 300

    def build_plan(
        self,
        config: LoiteringConfig,
        context_prompt: str | None = None,
    ) -> InferencePlan:
        stages: list = [
            Stage1Request(
                classes=list(config.classes),
                min_confidence=config.min_detection_confidence,
            )
        ]
        if config.use_vlm_context and context_prompt and context_prompt.strip():
            stages.append(
                Stage3Request(
                    prompt=_build_prompt(config, context_prompt),
                    user_context=context_prompt,
                    require_zone_overlap=config.min_zone_overlap,
                )
            )
        return InferencePlan(stages=stages)

    async def interpret(self, ctx: PresetContext) -> PresetVerdict:
        config = ctx.config
        assert isinstance(config, LoiteringConfig)

        candidates = filter_by_class(
            ctx.results.detections,
            config.classes,
            config.min_detection_confidence,
        )
        in_zone = match_detections_to_zones(candidates, ctx.zones, config.min_zone_overlap)
        if not in_zone:
            return PresetVerdict(matched=False, confidence=0.0, summary="Zone clear")

        now_ms = ctx.results.captured_at_ms
        # Outlive the dwell window so a brief occlusion does not reset the timer, but expire
        # soon enough that a later visit is counted separately.
        ttl = config.dwell_seconds * 3

        longest_dwell_ms = 0
        longest = in_zone[0]

        for match in in_zone:
            key = RedisKeys.dwell(ctx.trigger_id, subject_key(match.detection))
            existing = await ctx.state.get(key)

            if existing is None:
                await ctx.state.set(key, str(now_ms), ttl)
                continue

            try:
                first_seen_ms = int(existing)
            except ValueError:
                await ctx.state.set(key, str(now_ms), ttl)
                continue

            # Refresh the TTL so a continuously present subject never expires mid-dwell.
            await ctx.state.set(key, existing, ttl)

            dwell_ms = now_ms - first_seen_ms
            if dwell_ms > longest_dwell_ms:
                longest_dwell_ms = dwell_ms
                longest = match

        dwell_seconds = longest_dwell_ms // 1000
        required_ms = config.dwell_seconds * 1000

        if longest_dwell_ms < required_ms:
            return PresetVerdict(
                matched=False,
                confidence=0.0,
                summary=(f"Subject present for {dwell_seconds}s of {config.dwell_seconds}s"),
                # Someone is standing there — sample faster so the dwell measurement is
                # tight rather than quantised to the 3fps baseline.
                request_burst=True,
                evidence={
                    "dwellSeconds": dwell_seconds,
                    "requiredSeconds": config.dwell_seconds,
                },
            )

        # Confidence grows with overshoot: twice the dwell time is far less ambiguous than
        # only just crossing the line.
        overshoot = clamp01((longest_dwell_ms - required_ms) / required_ms)
        geometric = clamp01(longest.detection.confidence * (0.8 + 0.2 * overshoot))
        confidence, rejected = blend_vlm_verdict(geometric, ctx.results.vlm)

        evidence = {
            "dwellSeconds": dwell_seconds,
            "requiredSeconds": config.dwell_seconds,
            "geometric": round(geometric, 4),
            "zoneId": longest.zone.id if longest.zone else None,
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

        where = f" in {longest.zone.name}" if longest.zone else ""
        summary = (
            ctx.results.vlm.explanation
            if ctx.results.vlm
            else (f"{capitalise(longest.detection.label)} lingering{where} for {dwell_seconds}s")
        )

        return PresetVerdict(
            matched=True,
            confidence=confidence,
            summary=summary,
            evidence=evidence,
        )


def _build_prompt(config: LoiteringConfig, context: str) -> str:
    return "\n".join(
        [
            "You are reviewing a still frame from a fixed security camera.",
            f"A {' or '.join(config.classes)} has remained inside the monitored zone for at "
            f"least {config.dwell_seconds} seconds.",
            "",
            "The operator gave this additional instruction about what they care about:",
            f'"""{context.strip()}"""',
            "",
            "Decide whether this lingering is something the operator would want to be "
            "alerted about.",
            "If the operator described an exception and this frame fits it, it is NOT a match.",
            "",
            'Reply with JSON only: {"matches": boolean, "confidence": 0.0-1.0, '
            '"explanation": "one short sentence"}',
            "Write the explanation for the operator. Do not mention that you are a model.",
        ]
    )
