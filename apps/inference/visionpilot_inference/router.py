"""Model router: capability (+ preset) -> concrete provider instance.

This is the indirection that makes the white-label requirement structural rather than a
convention. Presets ask for a *capability*; this resolves which model actually serves it,
using the routing table the API publishes. Nothing downstream of here ever sees a model
name, and nothing upstream of here ever chooses one.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from visionpilot_contracts import Bus, Capability, ModelRouting, ModelRoutingEntry
from visionpilot_contracts.constants import REDIS_KEYS

from .providers import (
    AnthropicVlm,
    GoogleVlm,
    OpenAiVlm,
    ProviderError,
    YoloObjectDetector,
    YoloPoseEstimator,
)

log = logging.getLogger(__name__)


@dataclass
class ResolvedModel:
    binding_id: str
    provider_name: str
    model_ref: str
    params: dict[str, Any]
    instance: Any


class ModelRouter:
    """Resolves and caches provider instances.

    Resolution order for a capability is: a binding scoped to this specific preset, then
    the capability-wide default. That ordering is what lets an admin promote a fine-tuned
    checkpoint for one preset (say fall detection) while everything else keeps using the
    general model.
    """

    def __init__(self, bus: Bus) -> None:
        self.bus = bus
        self._routing: ModelRouting | None = None
        self._instances: dict[str, Any] = {}

    async def refresh(self) -> bool:
        """Reload the routing table. Returns True if it changed."""
        raw = await self.bus.client.get(REDIS_KEYS.MODEL_ROUTING)
        if raw is None:
            if self._routing is None:
                log.warning(
                    "no model routing table at %s — has the API started?",
                    REDIS_KEYS.MODEL_ROUTING,
                )
            return False

        try:
            routing = ModelRouting.model_validate_json(raw)
        except Exception as exc:  # noqa: BLE001
            log.error("invalid model routing table: %s", exc)
            return False

        if self._routing is not None and routing.revision == self._routing.revision:
            return False

        previous = self._routing
        self._routing = routing

        # Drop cached instances for bindings that changed or disappeared, so an activated
        # checkpoint takes effect without a restart. Unchanged bindings keep their loaded
        # model — reloading every model on any routing change would stall the fleet.
        if previous is not None:
            live = {e.bindingId: (e.modelRef, e.provider) for e in routing.entries}
            for binding_id in list(self._instances):
                entry = live.get(binding_id)
                stale = entry is None or any(
                    e.bindingId == binding_id
                    and (e.modelRef, e.provider) != entry
                    for e in previous.entries
                )
                if stale:
                    self._instances.pop(binding_id, None)
                    log.info("evicted cached provider for binding %s", binding_id)

        log.info(
            "model routing updated (revision %d, %d binding(s))",
            routing.revision,
            len(routing.entries),
        )
        return True

    def _find(self, capability: Capability, preset_id: str) -> ModelRoutingEntry | None:
        if self._routing is None:
            return None

        specific = next(
            (
                e
                for e in self._routing.entries
                if e.capability == capability and e.presetId == preset_id
            ),
            None,
        )
        if specific is not None:
            return specific

        return next(
            (
                e
                for e in self._routing.entries
                if e.capability == capability and e.presetId is None
            ),
            None,
        )

    def resolve(self, capability: Capability, preset_id: str) -> ResolvedModel:
        entry = self._find(capability, preset_id)
        if entry is None:
            raise ProviderError(
                f"no active ModelBinding for {capability} "
                f"(preset {preset_id!r}); an admin must bind one"
            )

        instance = self._instances.get(entry.bindingId)
        if instance is None:
            instance = self._build(entry)
            self._instances[entry.bindingId] = instance

        return ResolvedModel(
            binding_id=entry.bindingId,
            provider_name=entry.provider,
            model_ref=entry.modelRef,
            params=entry.params,
            instance=instance,
        )

    def _build(self, entry: ModelRoutingEntry) -> Any:
        provider = entry.provider
        if provider == "INTERNAL_YOLO":
            return YoloObjectDetector(entry.modelRef)
        if provider == "INTERNAL_POSE":
            return YoloPoseEstimator(entry.modelRef)
        if provider == "VLM_ANTHROPIC":
            return AnthropicVlm(entry.modelRef)
        if provider == "VLM_OPENAI":
            return OpenAiVlm(entry.modelRef)
        if provider == "VLM_GOOGLE":
            return GoogleVlm(entry.modelRef)
        raise ProviderError(f"unknown provider {provider!r}")

    @property
    def revision(self) -> int:
        return self._routing.revision if self._routing else 0
