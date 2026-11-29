"""SMS alerts via Twilio's REST API.

Called with httpx rather than the Twilio SDK: it is one form-encoded POST with basic auth,
and avoiding the SDK keeps its dependency tree out of the API image.
"""

from __future__ import annotations

import base64
import builtins
import logging
import os
from typing import Annotated, Any, ClassVar

import httpx
from pydantic import BaseModel, Field

from ..enums import ActionTier, ActionType
from ..schema import CamelModel
from .base import (
    ActionContext,
    ActionHandler,
    ActionResult,
    format_confidence,
    is_retryable_status,
)

log = logging.getLogger(__name__)

#: One GSM-7 segment. Past this, carriers bill per additional segment.
SMS_SEGMENT_LIMIT = 160

TWILIO_TIMEOUT_SECONDS = 15.0


class SmsConfig(CamelModel):
    recipients: Annotated[list[str], Field(min_length=1, max_length=10)] = Field(
        description="Phone numbers in international format, e.g. +2348012345678.",
    )
    #: Append a link to the event. Costs characters but is almost always worth it.
    include_link: bool = True
    #: Send as MMS with the snapshot attached where the carrier supports it. Off by default:
    #: MMS costs several times an SMS and fails silently on some carriers.
    attach_snapshot: bool = False

    @classmethod
    def _validate_e164(cls, value: str) -> str:
        import re

        if not re.fullmatch(r"\+[1-9]\d{6,14}", value):
            raise ValueError(f"{value!r} is not a valid international number (e.g. +2348012345678)")
        return value

    def model_post_init(self, _context: Any) -> None:
        for number in self.recipients:
            self._validate_e164(number)


class SmsActionHandler(ActionHandler):
    type: ClassVar[ActionType] = ActionType.SMS
    label: ClassVar[str] = "Send an SMS"
    description: ClassVar[str] = (
        "Texts one or more phone numbers with a short summary and a link to the event."
    )
    tier: ClassVar[ActionTier] = ActionTier.NOTIFY
    config_model: ClassVar[builtins.type[BaseModel]] = SmsConfig
    supports_thumbnail: ClassVar[bool] = True  # via MMS, when attach_snapshot is on
    supports_clip: ClassVar[bool] = False  # link only — never attach video to a text

    def resolve_targets(self, config: SmsConfig) -> list[str]:
        seen: dict[str, None] = {}
        for number in config.recipients:
            seen.setdefault(number.strip(), None)
        return list(seen)

    async def execute(
        self,
        ctx: ActionContext,
        config: SmsConfig,
        target: str,
        *,
        dry_run: bool = False,
    ) -> ActionResult:
        body = _render_body(ctx, config)

        if dry_run:
            segments = -(-len(body) // SMS_SEGMENT_LIMIT)
            log.info(
                "[sms:dry-run] to=%s (%d chars, %d segment(s))\n%s",
                target,
                len(body),
                segments,
                body,
            )
            return ActionResult(ok=True, provider_message_id=f"dry-run-{ctx.event_id}")

        sid = os.getenv("TWILIO_ACCOUNT_SID")
        token = os.getenv("TWILIO_AUTH_TOKEN")
        sender = os.getenv("TWILIO_FROM_NUMBER")
        if not sid or not token or not sender:
            # Configuration gap, not a transient fault — do not waste retries.
            return ActionResult(
                ok=False,
                error="Twilio credentials are not configured",
                retryable=False,
            )

        form: dict[str, str] = {"To": target, "From": sender, "Body": body}
        if config.attach_snapshot and ctx.thumbnail_url:
            form["MediaUrl"] = ctx.thumbnail_url

        credentials = base64.b64encode(f"{sid}:{token}".encode()).decode()

        try:
            async with httpx.AsyncClient(timeout=TWILIO_TIMEOUT_SECONDS) as client:
                response = await client.post(
                    f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json",
                    headers={
                        "Authorization": f"Basic {credentials}",
                        "Content-Type": "application/x-www-form-urlencoded",
                    },
                    data=form,
                )
        except httpx.HTTPError as exc:
            # Network error or timeout — always worth another attempt.
            return ActionResult(ok=False, error=str(exc), retryable=True)

        try:
            payload = response.json()
        except ValueError:
            payload = {}

        if response.status_code >= 400:
            code = payload.get("code")
            return ActionResult(
                ok=False,
                error=(
                    f"Twilio {response.status_code}"
                    f"{f' ({code})' if code else ''}: "
                    f"{payload.get('message', 'unknown error')}"
                ),
                retryable=is_retryable_status(response.status_code),
            )

        return ActionResult(ok=True, provider_message_id=payload.get("sid"))


def _render_body(ctx: ActionContext, config: SmsConfig) -> str:
    """Compose the message, budgeting characters so the common case stays one segment.

    The link is reserved first and the summary truncated around it — losing the tail of a
    sentence is far better than losing the link that lets someone actually look at the
    camera.
    """
    prefix = "VisionPilot: "
    suffix = f"\n{ctx.event_url}" if config.include_link and ctx.event_url else ""
    meta = (
        f" ({ctx.source_name}, {format_confidence(ctx.confidence)})"
        if ctx.show_confidence
        else f" ({ctx.source_name})"
    )

    available = SMS_SEGMENT_LIMIT - len(prefix) - len(suffix) - len(meta)
    summary = ctx.summary
    if len(summary) > max(available, 20):
        summary = summary[: max(available - 1, 19)] + "…"

    return f"{prefix}{summary}{meta}{suffix}"
