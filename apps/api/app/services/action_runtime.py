"""API side of the webhook, push and voice handlers (see ``visionpilot_core.actions.runtime``).

Owns everything the pure handlers must not: flag evaluation, the SSRF-guarded sender, push
subscription storage and the voice consent, rate and cap checks.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from visionpilot_core.actions.runtime import PushOutcome
from visionpilot_core.crypto import decrypt_secret
from visionpilot_core.devices.adapters import HttpRequest, HttpResponse, UnsafeTarget
from visionpilot_core.enums import ActionType, DeliveryStatus
from visionpilot_core.webpush import VapidKeys, WebPushError, build_push_request

from ..config import get_settings
from ..db import session_scope
from ..models import (
    ActionDelivery,
    Event,
    Organization,
    PushSubscription,
    TriggerAction,
    VoiceConsent,
)
from .flags import EvalContext, FlagService

log = logging.getLogger(__name__)

HttpSender = Callable[[HttpRequest], Awaitable[HttpResponse]]

#: Most subscriptions one delivery will fan out to. A runaway org cannot stall a worker.
MAX_FANOUT = 100
SENT_STATES = (DeliveryStatus.SENT, DeliveryStatus.DELIVERED, DeliveryStatus.ACKED)


def load_vapid_keys() -> VapidKeys | None:
    value = get_settings().VAPID_PRIVATE_KEY
    if not value:
        return None
    try:
        return VapidKeys.from_private_b64(value)
    except WebPushError as exc:
        log.error("web push disabled: %s", exc)
        return None


class ActionRuntimeService:
    def __init__(self, flags: FlagService, http_sender: HttpSender) -> None:
        self.flags = flags
        self.http_sender = http_sender

    async def feature_enabled(self, org_id: str, flag_key: str) -> bool:
        async with session_scope() as session:
            plan = (
                await session.execute(sa.select(Organization.plan).where(Organization.id == org_id))
            ).scalar_one_or_none()
            return await self.flags.is_enabled(
                session, flag_key, EvalContext(org_id=org_id, plan=plan)
            )

    async def http_send(self, request: HttpRequest) -> HttpResponse:
        return await self.http_sender(request)

    # ------------------------------------------------------------------ push

    async def push_send(self, org_id: str, target: str, message: dict[str, str]) -> PushOutcome:
        keys = load_vapid_keys()
        outcome = PushOutcome()
        if keys is None:
            return outcome
        subject = get_settings().VAPID_SUBJECT

        async with session_scope() as session:
            query = sa.select(PushSubscription).where(PushSubscription.org_id == org_id)
            if target != "*":
                query = query.where(PushSubscription.user_id == target)
            subs = (await session.execute(query.limit(MAX_FANOUT))).scalars().all()
            outcome.subscriptions = len(subs)

            for sub in subs:
                result = await self._push_one(sub, message, keys, subject)
                if result == "sent":
                    outcome.sent += 1
                    sub.last_success_at = datetime.now(UTC)
                elif result == "gone":
                    outcome.removed += 1
                    await session.delete(sub)
                elif result == "transient":
                    outcome.transient += 1
                else:
                    outcome.rejected += 1
        return outcome

    async def _push_one(
        self, sub: PushSubscription, message: dict[str, str], keys: VapidKeys, subject: str
    ) -> str:
        try:
            headers, body = build_push_request(
                endpoint=sub.endpoint,
                p256dh=sub.p256dh,
                auth=decrypt_secret(sub.auth_encrypted, get_settings().CREDENTIAL_ENCRYPTION_KEY),
                message=message,
                keys=keys,
                subject=subject,
            )
            response = await self.http_sender(
                HttpRequest(method="POST", url=sub.endpoint, headers=headers, body=body)
            )
        except UnsafeTarget:
            return "rejected"
        except WebPushError:
            return "rejected"
        except Exception as exc:  # noqa: BLE001 - network, TLS, timeout
            log.warning("push to %s failed: %s", sub.id, type(exc).__name__)
            return "transient"
        status = response.status
        if 200 <= status < 300:
            return "sent"
        if status in (404, 410):
            return "gone"
        if status in (408, 429) or status >= 500:
            return "transient"
        return "rejected"

    # ------------------------------------------------------------------ voice

    async def voice_refusal(self, org_id: str, phone: str, now: datetime) -> str | None:
        settings = get_settings()
        async with session_scope() as session:
            consent = (
                await session.execute(
                    sa.select(VoiceConsent.id)
                    .where(
                        VoiceConsent.org_id == org_id,
                        VoiceConsent.phone == phone,
                        VoiceConsent.revoked_at.is_(None),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if consent is None:
                return "No active consent recorded for this number"

            hourly = await _calls_since(session, org_id, now - timedelta(hours=1))
            if hourly >= settings.VOICE_MAX_CALLS_PER_HOUR:
                return "Hourly voice call limit reached"
            month_start = now.astimezone(UTC).replace(
                day=1, hour=0, minute=0, second=0, microsecond=0
            )
            if await _calls_since(session, org_id, month_start) >= settings.VOICE_MONTHLY_CAP:
                return "Monthly voice call cap reached"
        return None


async def _calls_since(session: AsyncSession, org_id: str, since: datetime) -> int:
    return int(
        (
            await session.execute(
                sa.select(sa.func.count(ActionDelivery.id))
                .join(TriggerAction, TriggerAction.id == ActionDelivery.trigger_action_id)
                .join(Event, Event.id == ActionDelivery.event_id)
                .where(
                    TriggerAction.type == ActionType.VOICE,
                    Event.org_id == org_id,
                    ActionDelivery.status.in_(SENT_STATES),
                    ActionDelivery.sent_at >= since,
                )
            )
        ).scalar_one()
    )
