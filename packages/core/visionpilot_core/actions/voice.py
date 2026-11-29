"""Place a phone call that reads the alert aloud (Twilio Programmable Voice).

A call is the most intrusive thing this product does, so the guards run before any request:

- Registration: outside dry run, ``VOICE_REGISTRATION_CONFIRMED=true`` must be set, meaning the
  operator has completed carrier and regulatory registration for the sending number. This is a
  declaration, not something the code can check.
- Consent: the runtime refuses numbers with no active consent record in the organisation.
- Quiet hours: optional local hours (the camera's timezone) during which no call is placed.
  A call skipped for quiet hours is not retried: the alert is stale by the time they end.
- Rate: a stricter hourly bucket and a monthly cap per organisation, enforced by the runtime.

Refusals are permanent failures so they use no retry budget and show up in the delivery log.
"""

from __future__ import annotations

import base64
import builtins
import logging
import os
import re
from datetime import UTC, datetime
from typing import Annotated, Any, ClassVar, Literal
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from pydantic import BaseModel, Field, model_validator

from ..enums import ActionTier, ActionType
from ..schema import CamelModel
from .base import ActionContext, ActionHandler, ActionResult, format_confidence, is_retryable_status
from .runtime import FLAG_VOICE, get_action_runtime

log = logging.getLogger(__name__)

TWILIO_TIMEOUT_SECONDS = 15.0


class VoiceConfig(CamelModel):
    recipients: Annotated[list[str], Field(min_length=1, max_length=5)] = Field(
        description="Phone numbers in international format, e.g. +2348012345678.",
    )
    language: Literal["en-US", "en-GB", "fr-FR", "de-DE", "es-ES", "pt-BR"] = Field(
        default="en-US", description="Language the message is read in."
    )
    quiet_hours_start: int | None = Field(
        default=None,
        ge=0,
        le=23,
        description="Hour (0-23, camera local time) when quiet hours begin. No calls are placed.",
    )
    quiet_hours_end: int | None = Field(
        default=None,
        ge=0,
        le=23,
        description="Hour (0-23, camera local time) when quiet hours end.",
    )

    @model_validator(mode="after")
    def _validate(self) -> VoiceConfig:
        for number in self.recipients:
            if not re.fullmatch(r"\+[1-9]\d{6,14}", number):
                raise ValueError(
                    f"{number!r} is not a valid international number (e.g. +2348012345678)"
                )
        if (self.quiet_hours_start is None) != (self.quiet_hours_end is None):
            raise ValueError("set both quiet hours start and end, or neither")
        if self.quiet_hours_start is not None and self.quiet_hours_start == self.quiet_hours_end:
            raise ValueError("quiet hours start and end must differ")
        return self


def in_quiet_hours(config: VoiceConfig, at: datetime, timezone: str) -> bool:
    """True when ``at`` falls in the configured window, which may wrap midnight."""
    start, end = config.quiet_hours_start, config.quiet_hours_end
    if start is None or end is None:
        return False
    try:
        local = at.astimezone(ZoneInfo(timezone))
    except (ZoneInfoNotFoundError, ValueError):
        local = at.astimezone(UTC)
    hour = local.hour
    return start <= hour < end if start < end else (hour >= start or hour < end)


class VoiceActionHandler(ActionHandler):
    type: ClassVar[ActionType] = ActionType.VOICE
    label: ClassVar[str] = "Place a phone call"
    description: ClassVar[str] = (
        "Calls a number and reads the alert aloud. Needs a recorded consent for each number."
    )
    tier: ClassVar[ActionTier] = ActionTier.NOTIFY
    config_model: ClassVar[builtins.type[BaseModel]] = VoiceConfig

    def resolve_targets(self, config: VoiceConfig) -> list[str]:
        return list(dict.fromkeys(number.strip() for number in config.recipients))

    async def execute(
        self,
        ctx: ActionContext,
        config: VoiceConfig,
        target: str,
        *,
        dry_run: bool = False,
        now: datetime | None = None,
    ) -> ActionResult:
        runtime = get_action_runtime()
        if runtime is not None and not await runtime.feature_enabled(ctx.org_id, FLAG_VOICE):
            return ActionResult(ok=False, error="Voice calls are disabled", retryable=False)

        when = now or datetime.now(UTC)
        if in_quiet_hours(config, when, ctx.timezone):
            return ActionResult(ok=False, error="Skipped: quiet hours", retryable=False)

        script = _script(ctx)
        if dry_run:
            log.info("[voice:dry-run] to=%s language=%s\n%s", target, config.language, script)
            return ActionResult(ok=True, provider_message_id=f"dry-run-{ctx.event_id}")

        if os.getenv("VOICE_REGISTRATION_CONFIRMED", "").lower() != "true":
            return ActionResult(
                ok=False,
                error="Voice is not enabled for production: number registration is unconfirmed",
                retryable=False,
            )
        if runtime is None:
            return ActionResult(ok=False, error="Voice is not configured", retryable=False)

        refusal = await runtime.voice_refusal(ctx.org_id, target, when)
        if refusal:
            return ActionResult(ok=False, error=refusal, retryable=False)

        sid = os.getenv("TWILIO_ACCOUNT_SID")
        token = os.getenv("TWILIO_AUTH_TOKEN")
        sender = os.getenv("TWILIO_FROM_NUMBER")
        if not sid or not token or not sender:
            return ActionResult(
                ok=False, error="Twilio credentials are not configured", retryable=False
            )

        say = f'<Say language="{config.language}">{escape(script)}</Say>'
        twiml = f'<Response>{say}<Pause length="1"/>{say}</Response>'
        credentials = base64.b64encode(f"{sid}:{token}".encode()).decode()
        try:
            async with httpx.AsyncClient(timeout=TWILIO_TIMEOUT_SECONDS) as client:
                response = await client.post(
                    f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Calls.json",
                    headers={"Authorization": f"Basic {credentials}"},
                    data={"To": target, "From": sender, "Twiml": twiml},
                )
        except httpx.HTTPError as exc:
            return ActionResult(ok=False, error=str(exc), retryable=True)

        try:
            payload: dict[str, Any] = response.json()
        except ValueError:
            payload = {}
        if response.status_code >= 400:
            code = payload.get("code")
            return ActionResult(
                ok=False,
                error=(
                    f"Twilio {response.status_code}{f' ({code})' if code else ''}: "
                    f"{payload.get('message', 'unknown error')}"
                ),
                retryable=is_retryable_status(response.status_code),
            )
        return ActionResult(ok=True, provider_message_id=payload.get("sid"))


def _script(ctx: ActionContext) -> str:
    where = f" at {ctx.source_location}" if ctx.source_location else ""
    confidence = f" Confidence {format_confidence(ctx.confidence)}." if ctx.show_confidence else ""
    return (
        f"VisionPilot alert. {ctx.preset_label} on camera {ctx.source_name}{where}. "
        f"{ctx.summary}.{confidence}"
    )
