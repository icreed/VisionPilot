"""The ActionHandler contract.

Contract rules, each earning its place:

- ``resolve_targets`` and ``execute`` are separate so the orchestrator can create one
  delivery row per recipient *before* sending. Fan-out to five numbers yields five
  independently retryable rows, and a partial failure is visible instead of hidden behind
  one aggregate status.
- ``execute`` handles exactly one target and must be safe to call twice for the same
  (event, action, target). The orchestrator's idempotency key is the primary guard.
- ``tier`` decides whether the orchestrator may fire without a human. Anything hard to
  reverse must be HIGH_CONSEQUENCE.
"""

from __future__ import annotations

import builtins
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from typing import Any, ClassVar

from pydantic import BaseModel

from ..enums import ActionTier, ActionType


@dataclass(slots=True)
class ActionContext:
    """Read-only view of the event an action is reacting to."""

    event_id: str
    org_id: str
    trigger_id: str
    trigger_name: str
    source_id: str
    source_name: str
    preset_label: str
    summary: str
    confidence: float
    captured_at: datetime
    #: Deep link into the web app for this event.
    event_url: str
    source_location: str | None = None
    #: Short-lived signed URLs. None if media is still muxing or disabled for this action.
    thumbnail_url: str | None = None
    clip_url: str | None = None
    #: Recipient-specific acknowledgement link, which stops escalation when opened.
    ack_url: str | None = None
    timezone: str = "UTC"
    #: False for system alerts (camera offline, tamper), where a detection confidence is
    #: meaningless and must not be read out or texted.
    show_confidence: bool = True


@dataclass(slots=True)
class ActionResult:
    ok: bool
    #: Provider-side identifier, for reconciling delivery webhooks later.
    provider_message_id: str | None = None
    error: str | None = None
    #: False for permanent failures (invalid address, unsubscribed) so the orchestrator
    #: stops burning its attempt budget on something that can never succeed.
    retryable: bool = True
    #: True when the far end confirmed the effect (a device ack with matching state). The
    #: orchestrator records DELIVERED instead of SENT, since "sent" is all a message can claim.
    delivered: bool = False


class ActionHandler(ABC):
    type: ClassVar[ActionType]
    label: ClassVar[str]
    description: ClassVar[str]
    tier: ClassVar[ActionTier]
    #: Validates TriggerAction.config; the web builder renders its form from this model.
    config_model: ClassVar[builtins.type[BaseModel]]
    #: Can this channel carry a still image? Drives the include-thumbnail toggle.
    supports_thumbnail: ClassVar[bool] = False
    #: Can it carry video, inline or by link? Drives the include-clip toggle.
    supports_clip: ClassVar[bool] = False

    @abstractmethod
    def resolve_targets(self, config: Any) -> list[str]:
        """Expand config into concrete destinations.

        Must be deterministic: the orchestrator derives idempotency keys from these values,
        so an unstable ordering or inconsistent normalisation would defeat deduplication.
        """

    @abstractmethod
    async def execute(
        self,
        ctx: ActionContext,
        config: Any,
        target: str,
        *,
        dry_run: bool = False,
    ) -> ActionResult:
        """Deliver to one target."""

    # ------------------------------------------------------------------ helpers

    def parse_config(self, raw: Any) -> BaseModel:
        return self.config_model.model_validate(raw or {})

    def dump_config(self, config: BaseModel) -> dict[str, Any]:
        """Config as stored and as sent to the browser: camelCase, JSON-safe."""
        return config.model_dump(mode="json", by_alias=True)

    def describe(self) -> dict[str, Any]:
        return {
            "type": self.type.value,
            "label": self.label,
            "description": self.description,
            "tier": self.tier.value,
            "supportsThumbnail": self.supports_thumbnail,
            "supportsClip": self.supports_clip,
            "defaultConfig": _safe_defaults(self.config_model),
            "configJsonSchema": self.config_model.model_json_schema(),
            "available": True,
        }


def _safe_defaults(model: type[BaseModel]) -> dict[str, Any]:
    """Best-effort default config for the UI.

    A recipient list is required with no sensible default, so instantiating the model raises.
    Partial defaults are still worth returning — the optional fields get pre-filled and only
    the address list starts empty, which is what we want for an address list anyway.
    """
    try:
        return model().model_dump(mode="json", by_alias=True)
    except Exception:  # noqa: BLE001 - validation error shape varies by model
        defaults: dict[str, Any] = {}
        for name, field in model.model_fields.items():
            if field.is_required():
                continue
            key = field.alias or name
            value = field.get_default(call_default_factory=True)
            if value is not None:
                defaults[key] = value
        return defaults


def is_retryable_status(status: int) -> bool:
    """Map an HTTP status onto retry semantics.

    429 and 5xx are transient. Other 4xx are permanent — an invalid email address will never
    succeed, and retrying burns the budget a genuinely transient failure needs.
    """
    return status == 429 or status >= 500


def format_confidence(confidence: float) -> str:
    return f"{round(confidence * 100)}%"


def format_captured_at(at: datetime, timezone: str = "UTC") -> str:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        localised = at.astimezone(ZoneInfo(timezone))
    except (ZoneInfoNotFoundError, ValueError):
        localised = at
    return localised.strftime("%d %b %Y, %H:%M:%S %Z").strip()
