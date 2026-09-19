"""The preset catalog.

Adding a detectable activity is: write one module implementing ``DetectorPreset``, then
append it to ``PRESET_LIST``. The API exposes it, the trigger builder renders its config form
from the model's JSON Schema, and the ModelRouter resolves its capability. **No other file
changes** — not the API, not the frontend, not the workers.

Presets are registered by their stable ``id``, which is persisted on ``Trigger.preset_id``,
so an id must never be renamed once shipped.
"""

from __future__ import annotations

from .base import DetectorPreset, PresetContext
from .fall_detected import FallDetectedConfig, FallDetectedPreset
from .loitering import LoiteringConfig, LoiteringPreset
from .person_in_zone import PersonInZoneConfig, PersonInZonePreset

#: The single place a new preset is registered.
PRESET_LIST: list[DetectorPreset] = [
    PersonInZonePreset(),
    LoiteringPreset(),
    FallDetectedPreset(),
]

_REGISTRY: dict[str, DetectorPreset] = {}
for _preset in PRESET_LIST:
    if _preset.id in _REGISTRY:
        raise RuntimeError(f"Duplicate preset id: {_preset.id}")
    _REGISTRY[_preset.id] = _preset


class UnknownPresetError(LookupError):
    """Raised when a trigger references a preset that is not registered.

    Happens in practice after a rolled-back deploy, so callers should degrade rather than
    crash: skip the trigger, keep the rest of the camera working.
    """


def get_preset(preset_id: str) -> DetectorPreset | None:
    return _REGISTRY.get(preset_id)


def require_preset(preset_id: str) -> DetectorPreset:
    preset = _REGISTRY.get(preset_id)
    if preset is None:
        raise UnknownPresetError(
            f"Unknown preset {preset_id!r}. Registered: {', '.join(sorted(_REGISTRY))}"
        )
    return preset


def list_presets() -> list[DetectorPreset]:
    return list(PRESET_LIST)


def describe_presets() -> list[dict]:
    """Serialisable catalog for the web app's preset picker."""
    return [p.describe() for p in PRESET_LIST]


__all__ = [
    "DetectorPreset",
    "describe_presets",
    "FallDetectedConfig",
    "FallDetectedPreset",
    "get_preset",
    "list_presets",
    "LoiteringConfig",
    "LoiteringPreset",
    "PersonInZoneConfig",
    "PersonInZonePreset",
    "PRESET_LIST",
    "PresetContext",
    "require_preset",
    "UnknownPresetError",
]
