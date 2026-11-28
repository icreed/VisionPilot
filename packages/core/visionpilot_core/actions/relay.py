"""Switch a hardware device: own low-voltage relay or a supported third-party switch.

This module only knows the contract. The command itself (signing, publishing, awaiting the
ack, adapters) lives in the API's device service, which registers itself with
:func:`set_relay_dispatcher` at startup. Keeping that split means the handler stays free of
database and broker code, and tests can drop in a fake dispatcher.

Reliability semantics:

- The command id is derived from (event, trigger, device, state, duration). A retry after a
  timeout re-sends the *same* command id with a fresh nonce, so a device that already acted
  but whose ack was lost answers with its earlier ack instead of actuating twice.
- ``delivered`` is true only after the device acked with a matching state.
- Timeouts are retryable. Rejections, offline devices, safety violations and disabled
  features are permanent: waiting does not fix them, and a stale actuation is dangerous.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, ClassVar, Protocol

from pydantic import Field, model_validator

from ..devices.safety import ABSOLUTE_MAX_ON_SECONDS
from ..enums import ActionTier, ActionType
from ..schema import CamelModel
from .base import ActionContext, ActionHandler, ActionResult


class RelayConfig(CamelModel):
    device_id: str = Field(
        min_length=1,
        max_length=32,
        description="The device to switch. Must belong to your organisation.",
    )
    state: bool = Field(default=True, description="True switches the output on, false off.")
    duration_seconds: int | None = Field(
        default=30,
        ge=1,
        le=ABSOLUTE_MAX_ON_SECONDS,
        description=(
            "How long to stay on. Required when switching on. The device's own maximum "
            "on-time always applies and may shorten it."
        ),
    )

    @model_validator(mode="after")
    def _duration_for_on(self) -> RelayConfig:
        if self.state and self.duration_seconds is None:
            raise ValueError("durationSeconds is required when switching on")
        if not self.state:
            self.duration_seconds = None
        return self


@dataclass(slots=True)
class RelayOutcome:
    ok: bool
    command_id: str | None = None
    error: str | None = None
    retryable: bool = False


class RelayDispatcher(Protocol):
    async def dispatch(
        self,
        *,
        org_id: str,
        device_id: str,
        state: bool,
        duration_s: int | None,
        command_id: str,
        event_id: str | None,
    ) -> RelayOutcome: ...


_dispatcher: RelayDispatcher | None = None


def set_relay_dispatcher(dispatcher: RelayDispatcher | None) -> None:
    global _dispatcher  # noqa: PLW0603 - process-wide wiring, set once at startup
    _dispatcher = dispatcher


def get_relay_dispatcher() -> RelayDispatcher | None:
    return _dispatcher


def relay_command_id(
    event_id: str, trigger_id: str, device_id: str, state: bool, duration: int | None
) -> str:
    raw = f"{event_id}:{trigger_id}:{device_id}:{int(state)}:{duration or 0}"
    return "cmd_" + hashlib.sha256(raw.encode()).hexdigest()[:32]


class RelayActionHandler(ActionHandler):
    type: ClassVar[ActionType] = ActionType.RELAY
    label: ClassVar[str] = "Switch a hardware device"
    description: ClassVar[str] = (
        "Switches a low-voltage relay or a supported smart plug to drive a siren, strobe or "
        "similar. Own relay outputs are dry contact only. Mains loads need a certified plug."
    )
    # Physical world, so never NOTIFY. A device flagged requires_confirmation escalates this
    # to HIGH_CONSEQUENCE at planning time.
    tier: ClassVar[ActionTier] = ActionTier.PHYSICAL
    config_model = RelayConfig

    def resolve_targets(self, config: Any) -> list[str]:
        return [config.device_id]

    async def execute(
        self,
        ctx: ActionContext,
        config: Any,
        target: str,
        *,
        dry_run: bool = False,
    ) -> ActionResult:
        if dry_run:
            return ActionResult(ok=True, provider_message_id=f"dry-run:{target}")

        dispatcher = _dispatcher
        if dispatcher is None:
            return ActionResult(ok=False, error="Device service is not available", retryable=True)

        command_id = relay_command_id(
            ctx.event_id, ctx.trigger_id, target, config.state, config.duration_seconds
        )
        outcome = await dispatcher.dispatch(
            org_id=ctx.org_id,
            device_id=target,
            state=config.state,
            duration_s=config.duration_seconds,
            command_id=command_id,
            event_id=ctx.event_id,
        )
        if outcome.ok:
            return ActionResult(
                ok=True, provider_message_id=outcome.command_id or command_id, delivered=True
            )
        return ActionResult(ok=False, error=outcome.error, retryable=outcome.retryable)
