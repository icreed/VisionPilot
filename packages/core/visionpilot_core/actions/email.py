"""Email alerts via Resend's REST API.

Called with httpx rather than an SDK: one less dependency, and the retry semantics stay
visible here instead of buried in a client library.
"""

from __future__ import annotations

import builtins
import html
import logging
import os
from typing import Annotated, ClassVar

import httpx
from pydantic import BaseModel, EmailStr, Field

from ..enums import ActionTier, ActionType
from ..schema import CamelModel
from .base import (
    ActionContext,
    ActionHandler,
    ActionResult,
    format_captured_at,
    format_confidence,
    is_retryable_status,
)

log = logging.getLogger(__name__)

RESEND_TIMEOUT_SECONDS = 15.0


class EmailConfig(CamelModel):
    recipients: Annotated[list[EmailStr], Field(min_length=1, max_length=25)] = Field(
        description="Who should receive this alert.",
    )
    subject_prefix: Annotated[str, Field(max_length=40)] = "[VisionPilot]"
    #: Include the evidence thumbnail inline in the body.
    embed_thumbnail: bool = True


class EmailActionHandler(ActionHandler):
    type: ClassVar[ActionType] = ActionType.EMAIL
    label: ClassVar[str] = "Send an email"
    description: ClassVar[str] = (
        "Emails one or more addresses with the detection summary, a snapshot, and a link "
        "to the clip."
    )
    tier: ClassVar[ActionTier] = ActionTier.NOTIFY
    config_model: ClassVar[builtins.type[BaseModel]] = EmailConfig
    supports_thumbnail: ClassVar[bool] = True
    supports_clip: ClassVar[bool] = True

    def resolve_targets(self, config: EmailConfig) -> list[str]:
        # Deduplicate and normalise: the orchestrator derives idempotency keys from these,
        # so "A@x.com" and "a@x.com" must not become two deliveries.
        seen: dict[str, None] = {}
        for address in config.recipients:
            seen.setdefault(str(address).strip().lower(), None)
        return list(seen)

    async def execute(
        self,
        ctx: ActionContext,
        config: EmailConfig,
        target: str,
        *,
        dry_run: bool = False,
    ) -> ActionResult:
        subject = f"{config.subject_prefix} {ctx.preset_label} — {ctx.source_name}".strip()
        text = _render_text(ctx)

        if dry_run:
            log.info("[email:dry-run] to=%s subject=%r\n%s", target, subject, text)
            return ActionResult(ok=True, provider_message_id=f"dry-run-{ctx.event_id}")

        api_key = os.getenv("RESEND_API_KEY")
        sender = os.getenv("ALERT_FROM_EMAIL")
        if not api_key or not sender:
            # Configuration gap, not a transient fault — do not waste retries.
            return ActionResult(
                ok=False,
                error="RESEND_API_KEY or ALERT_FROM_EMAIL is not configured",
                retryable=False,
            )

        try:
            async with httpx.AsyncClient(timeout=RESEND_TIMEOUT_SECONDS) as client:
                response = await client.post(
                    "https://api.resend.com/emails",
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                        # Resend honours this for at-least-once safety on its side too.
                        "Idempotency-Key": f"{ctx.event_id}:{target}",
                    },
                    json={
                        "from": sender,
                        "to": [target],
                        "subject": subject,
                        "html": _render_html(ctx, config),
                        "text": text,
                    },
                )
        except httpx.HTTPError as exc:
            return ActionResult(ok=False, error=str(exc), retryable=True)

        if response.status_code >= 400:
            return ActionResult(
                ok=False,
                error=f"Resend {response.status_code}: {response.text[:300]}",
                retryable=is_retryable_status(response.status_code),
            )

        try:
            payload = response.json()
        except ValueError:
            payload = {}
        return ActionResult(ok=True, provider_message_id=payload.get("id"))


def _render_text(ctx: ActionContext) -> str:
    lines = [
        f"{ctx.preset_label} — {ctx.summary}",
        "",
        f"Camera:     {ctx.source_name}"
        + (f" ({ctx.source_location})" if ctx.source_location else ""),
        f"Trigger:    {ctx.trigger_name}",
        f"Detected:   {format_captured_at(ctx.captured_at, ctx.timezone)}",
        f"Confidence: {format_confidence(ctx.confidence)}",
        "",
        f"View event: {ctx.event_url}",
    ]
    if ctx.clip_url:
        lines.append(f"Clip:       {ctx.clip_url}")
    if ctx.ack_url:
        lines += ["", f"Acknowledge: {ctx.ack_url}"]
    lines += ["", "Analysed by VisionPilot AI."]
    return "\n".join(lines)


def _render_html(ctx: ActionContext, config: EmailConfig) -> str:
    """Inline styles, table-free layout: broadest client support with the least markup.

    Deliberately plain — an alert email is read in three seconds on a phone.
    """
    # Summaries can contain model-authored text, so everything interpolated is escaped.
    esc = html.escape

    thumb = ""
    if config.embed_thumbnail and ctx.thumbnail_url:
        thumb = (
            f'<img src="{esc(ctx.thumbnail_url, quote=True)}" alt="Detection snapshot" '
            'style="width:100%;max-width:560px;border-radius:8px;display:block;'
            'margin:0 0 20px" />'
        )

    clip_button = ""
    if ctx.clip_url:
        clip_button = (
            f'<a href="{esc(ctx.clip_url, quote=True)}" '
            'style="display:inline-block;padding:10px 18px;background:#111827;color:#fff;'
            'border-radius:6px;text-decoration:none;font-size:14px;margin-right:8px">'
            "Watch clip</a>"
        )

    ack_button = ""
    if ctx.ack_url:
        ack_button = (
            f'<a href="{esc(ctx.ack_url, quote=True)}" '
            'style="display:inline-block;padding:10px 18px;background:#059669;color:#fff;'
            'border-radius:6px;text-decoration:none;font-size:14px">Acknowledge</a>'
        )

    location = f" — {esc(ctx.source_location)}" if ctx.source_location else ""

    return f"""<!doctype html>
<html><body style="margin:0;padding:24px;background:#f3f4f6;
                   font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif">
  <div style="max-width:600px;margin:0 auto;background:#fff;border-radius:12px;padding:28px">
    <p style="margin:0 0 6px;font-size:12px;letter-spacing:.08em;text-transform:uppercase;
              color:#6b7280">{esc(ctx.preset_label)}</p>
    <h1 style="margin:0 0 20px;font-size:20px;line-height:1.35;color:#111827">
      {esc(ctx.summary)}
    </h1>
    {thumb}
    <div style="font-size:14px;color:#374151;line-height:1.9;margin-bottom:22px">
      <div><strong style="color:#111827">Camera</strong>
           &nbsp;{esc(ctx.source_name)}{location}</div>
      <div><strong style="color:#111827">Trigger</strong>
           &nbsp;{esc(ctx.trigger_name)}</div>
      <div><strong style="color:#111827">Detected</strong>
           &nbsp;{esc(format_captured_at(ctx.captured_at, ctx.timezone))}</div>
      <div><strong style="color:#111827">Confidence</strong>
           &nbsp;{format_confidence(ctx.confidence)}</div>
    </div>
    <div style="margin-bottom:24px">
      <a href="{esc(ctx.event_url, quote=True)}"
         style="display:inline-block;padding:10px 18px;background:#2563eb;color:#fff;
                border-radius:6px;text-decoration:none;font-size:14px;margin-right:8px">
        Open event
      </a>
      {clip_button}{ack_button}
    </div>
    <p style="margin:0;padding-top:18px;border-top:1px solid #e5e7eb;font-size:12px;
              color:#9ca3af">
      Analysed by VisionPilot AI.
    </p>
  </div>
</body></html>"""
