"""Web Push to the browsers and installed PWAs of your team.

One delivery per target. A target is a user id, or ``*`` for every subscription in the
organisation. The runtime fans a target out to that user's subscriptions, encrypts for each,
and deletes subscriptions the push service reports gone (404 or 410).

The notification carries a title, a one line body and a relative link, never media: the
service worker shows it and opens the link, where the signed-in app loads the event.
"""

from __future__ import annotations

import builtins
import logging
from typing import Annotated, ClassVar
from urllib.parse import urlsplit

from pydantic import BaseModel, Field

from ..enums import ActionTier, ActionType
from ..schema import CamelModel
from .base import ActionContext, ActionHandler, ActionResult, format_confidence
from .runtime import FLAG_PUSH, get_action_runtime

log = logging.getLogger(__name__)

ALL_USERS = "*"


class PushConfig(CamelModel):
    user_ids: Annotated[list[str], Field(max_length=50)] = Field(
        default_factory=list,
        description="Users to notify. Leave empty to notify everyone in your organisation.",
    )


class PushActionHandler(ActionHandler):
    type: ClassVar[ActionType] = ActionType.PUSH
    label: ClassVar[str] = "Push notification"
    description: ClassVar[str] = (
        "Sends a notification to the VisionPilot app on subscribed phones and browsers."
    )
    tier: ClassVar[ActionTier] = ActionTier.NOTIFY
    config_model: ClassVar[builtins.type[BaseModel]] = PushConfig

    def resolve_targets(self, config: PushConfig) -> list[str]:
        ids = sorted({value.strip() for value in config.user_ids if value.strip()})
        return ids or [ALL_USERS]

    async def execute(
        self,
        ctx: ActionContext,
        config: PushConfig,
        target: str,
        *,
        dry_run: bool = False,
    ) -> ActionResult:
        runtime = get_action_runtime()
        if runtime is not None and not await runtime.feature_enabled(ctx.org_id, FLAG_PUSH):
            return ActionResult(ok=False, error="Push notifications are disabled", retryable=False)

        message = {
            "title": f"{ctx.preset_label}: {ctx.source_name}",
            "body": f"{ctx.summary} ({format_confidence(ctx.confidence)})"[:200],
            "url": urlsplit(ctx.event_url).path or "/events",
            "tag": ctx.event_id,
        }
        if dry_run:
            log.info("[push:dry-run] to=%s %s", target, message["title"])
            return ActionResult(ok=True, provider_message_id=f"dry-run-{ctx.event_id}")
        if runtime is None:
            return ActionResult(ok=False, error="Push is not configured", retryable=False)

        outcome = await runtime.push_send(ctx.org_id, target, message)
        if outcome.sent > 0:
            return ActionResult(ok=True, provider_message_id=f"{ctx.event_id}:{outcome.sent}")
        if outcome.transient > 0:
            return ActionResult(
                ok=False,
                error=f"Push service unavailable for {outcome.transient} subscription(s)",
                retryable=True,
            )
        if outcome.subscriptions == 0:
            return ActionResult(
                ok=False, error="No push subscriptions for this target", retryable=False
            )
        return ActionResult(
            ok=False,
            error=(
                f"Push rejected: {outcome.rejected} refused, {outcome.removed} expired and removed"
            ),
            retryable=False,
        )
