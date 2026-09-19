"""The action catalog.

Adding a trigger action is: write one module implementing ``ActionHandler``, then append it
to ``HANDLER_LIST``. The orchestrator picks it up, the trigger builder renders its config
form from the model's JSON Schema, and tier enforcement applies automatically. **No other
file changes** — this is the extension point the whole action layer is built around.
"""

from __future__ import annotations

import os

from ..enums import ActionTier, ActionType
from .base import ActionContext, ActionHandler, ActionResult
from .email import EmailActionHandler, EmailConfig
from .sms import SmsActionHandler, SmsConfig

#: The single place a new action is registered.
HANDLER_LIST: list[ActionHandler] = [
    EmailActionHandler(),
    SmsActionHandler(),
]

_REGISTRY: dict[ActionType, ActionHandler] = {}
for _handler in HANDLER_LIST:
    if _handler.type in _REGISTRY:
        raise RuntimeError(f"Duplicate action handler: {_handler.type}")
    _REGISTRY[_handler.type] = _handler


#: Types the schema and UI know about but that have no handler yet. Surfaced to the web app
#: as unavailable so the roadmap is visible without pretending they work. Each becomes a
#: real entry above by adding one module.
PLANNED_ACTIONS: list[dict] = [
    {
        "type": ActionType.VOICE.value,
        "label": "Place a phone call",
        "description": (
            "Calls a number and reads the alert aloud. The right escalation step when an "
            "SMS goes unacknowledged."
        ),
        "tier": ActionTier.NOTIFY.value,
    },
    {
        "type": ActionType.PUSH.value,
        "label": "Push to the mobile app",
        "description": ("Sends the alert with snapshot and clip to the VisionPilot mobile app."),
        "tier": ActionTier.NOTIFY.value,
    },
    {
        "type": ActionType.WEBHOOK.value,
        "label": "Call a webhook",
        "description": "POSTs the event payload to your own endpoint for custom integrations.",
        "tier": ActionTier.NOTIFY.value,
    },
    {
        "type": ActionType.RELAY.value,
        "label": "Switch a hardware device",
        "description": (
            "Sends a boolean to an IoT relay to drive an alarm, strobe, gate, or lock. "
            "Requires an on-premise connector."
        ),
        # Physical world, so it can never be NOTIFY. A device flagged requires_confirmation
        # escalates this to HIGH_CONSEQUENCE at dispatch time.
        "tier": ActionTier.PHYSICAL.value,
    },
]


class UnknownActionError(LookupError):
    """Raised for an action type with no registered handler."""


def get_action_handler(action_type: ActionType | str) -> ActionHandler | None:
    key = ActionType(action_type) if isinstance(action_type, str) else action_type
    return _REGISTRY.get(key)


def require_action_handler(action_type: ActionType | str) -> ActionHandler:
    handler = get_action_handler(action_type)
    if handler is None:
        available = ", ".join(sorted(t.value for t in _REGISTRY))
        raise UnknownActionError(
            f"No handler registered for action type {action_type!r}. Available: {available}"
        )
    return handler


def list_action_handlers() -> list[ActionHandler]:
    return list(HANDLER_LIST)


def describe_actions() -> list[dict]:
    """Catalog for the web app: implemented handlers first, then the roadmap."""
    implemented = [h.describe() for h in HANDLER_LIST]
    planned = [
        {
            **entry,
            "supportsThumbnail": False,
            "supportsClip": False,
            "defaultConfig": {},
            "configJsonSchema": {},
            "available": False,
        }
        for entry in PLANNED_ACTIONS
    ]
    return implemented + planned


def requires_human_confirmation(
    tier: ActionTier,
    device_requires_confirmation: bool = False,
) -> bool:
    """Does this action need a person before it runs?

    HIGH_CONSEQUENCE always does. The device flag lets a single device escalate an otherwise
    PHYSICAL action — a strobe can fire on its own, a door lock on the same handler cannot.
    """
    return tier is ActionTier.HIGH_CONSEQUENCE or device_requires_confirmation


def is_dry_run() -> bool:
    """Dry-run unless explicitly disabled, so a misconfigured deploy cannot spam people."""
    return os.getenv("NOTIFICATIONS_DRY_RUN", "true").lower() != "false"


__all__ = [
    "ActionContext",
    "ActionHandler",
    "ActionResult",
    "describe_actions",
    "EmailActionHandler",
    "EmailConfig",
    "get_action_handler",
    "HANDLER_LIST",
    "is_dry_run",
    "list_action_handlers",
    "PLANNED_ACTIONS",
    "require_action_handler",
    "requires_human_confirmation",
    "SmsActionHandler",
    "SmsConfig",
    "UnknownActionError",
]
