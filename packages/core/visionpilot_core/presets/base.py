"""The DetectorPreset contract.

A preset is a detectable activity offered to users. Rules every one must follow:

- It declares a *capability*, never a model. The ModelRouter resolves the binding, which is
  what keeps model names off user-facing surfaces.
- ``summary`` is user-facing copy and must never mention a provider or weights file.
- ``interpret`` must be pure with respect to everything except ``state``, so verdicts are
  reproducible when replaying stored frames during threshold tuning.

Both the API and the inference worker import this module directly, so a rule exists in
exactly one place.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, ClassVar

from pydantic import BaseModel

from ..contracts import InferencePlan, PresetVerdict, StageResults, ZoneRef
from ..enums import Capability, PresetCategory, ZoneRequirement
from ..state import PresetState


@dataclass(slots=True)
class PresetContext:
    """Everything a preset needs to judge one frame."""

    trigger_id: str
    config: BaseModel
    results: StageResults
    state: PresetState
    #: Zones attached to the trigger. Empty means evaluate the whole frame.
    zones: list[ZoneRef] = field(default_factory=list)
    #: The user's "Add Context" text. None when unset or unsupported.
    context_prompt: str | None = None


class DetectorPreset(ABC):
    #: Stable registry key, persisted on Trigger.preset_id. Never rename once shipped.
    id: ClassVar[str]
    label: ClassVar[str]
    description: ClassVar[str]
    category: ClassVar[PresetCategory]
    #: Deepest capability this preset can require.
    capability: ClassVar[Capability]
    #: Does the "Add Context" box apply? Drives UI visibility.
    supports_context: ClassVar[bool] = True
    #: Drives the zone editor, and is enforced on save.
    zone_requirement: ClassVar[ZoneRequirement] = ZoneRequirement.OPTIONAL
    #: Validates Trigger.config. The web builder renders its form from this model's
    #: JSON Schema, so a new preset ships a working config UI with no frontend work.
    config_model: ClassVar[type[BaseModel]]
    #: Recommended starting values when a user first picks this preset. A fall detector and
    #: an intrusion rule want very different bars, so these are per-preset rather than
    #: global defaults.
    default_confidence_threshold: ClassVar[float] = 0.6
    default_cooldown_seconds: ClassVar[int] = 180

    @abstractmethod
    def build_plan(
        self,
        config: Any,
        context_prompt: str | None = None,
    ) -> InferencePlan:
        """Declare which cascade stages should run for this configuration."""

    @abstractmethod
    async def interpret(self, ctx: PresetContext) -> PresetVerdict:
        """Turn raw stage output into a decision."""

    # ------------------------------------------------------------------ helpers

    def parse_config(self, raw: Any) -> BaseModel:
        """Validate and normalise stored config, applying model defaults.

        A partial config from the UI is stored complete, so a later change to a default
        cannot silently alter the behaviour of an existing trigger.
        """
        return self.config_model.model_validate(raw or {})

    def dump_config(self, config: BaseModel) -> dict[str, Any]:
        """Config as stored and as sent to the browser: camelCase, JSON-safe."""
        return config.model_dump(mode="json", by_alias=True)

    def describe(self) -> dict[str, Any]:
        """Serialisable descriptor for the web app's preset picker."""
        return {
            "id": self.id,
            "label": self.label,
            "description": self.description,
            "category": self.category.value,
            "capability": self.capability.value,
            "supportsContext": self.supports_context,
            "zoneRequirement": self.zone_requirement.value,
            # by_alias so the pre-filled values use the same spelling as the schema the
            # form is generated from. Without it the UI would seed snake_case keys against
            # a camelCase schema and every field would look untouched.
            "defaultConfig": self.config_model().model_dump(mode="json", by_alias=True),
            "defaultConfidenceThreshold": self.default_confidence_threshold,
            "defaultCooldownSeconds": self.default_cooldown_seconds,
            "configJsonSchema": self.config_model.model_json_schema(),
        }
