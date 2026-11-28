"""API side of the webhook, push and voice handlers (see ``visionpilot_core.actions.runtime``).

Owns everything the pure handlers must not: flag evaluation, the SSRF-guarded sender, push
subscription storage and the voice consent, rate and cap checks.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from visionpilot_core.actions.runtime import PushOutcome
from visionpilot_core.crypto import decrypt_secret
from visionpilot_core.devices.adapters import HttpRequest, HttpResponse, UnsafeTarget
from visionpilot_core.enums import DeliveryStatus
from visionpilot_core.webpush import VapidKeys, WebPushError, build_push_request

from ..config import get_settings
from ..db import rowcount, session_scope
from ..models import (
    Organization,
    PushSubscription,
    VoiceConsent,
    VoiceQuotaCounter,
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

            # Reserve a slot in each window with one conditional UPDATE each. Both commit or
            # neither does, so a refused monthly cap does not burn an hourly slot.
            utc = now.astimezone(UTC)
            hour_bucket = f"h{utc:%Y%m%d%H}"
            month_bucket = f"m{utc:%Y%m}"
            if not await _reserve(session, org_id, hour_bucket, settings.VOICE_MAX_CALLS_PER_HOUR):
                await session.rollback()
                return "Hourly voice call limit reached"
            if not await _reserve(session, org_id, month_bucket, settings.VOICE_MONTHLY_CAP):
                await session.rollback()
                return "Monthly voice call cap reached"
            # Old hourly rows are never read again.
            await session.execute(
                sa.delete(VoiceQuotaCounter).where(
                    VoiceQuotaCounter.org_id == org_id,
                    VoiceQuotaCounter.bucket.like("h%"),
                    VoiceQuotaCounter.bucket < hour_bucket,
                )
            )
            await session.commit()
        return None


async def _reserve(session: AsyncSession, org_id: str, bucket: str, cap: int) -> bool:
    """Take one slot below ``cap``. The UPDATE is atomic, so concurrent callers cannot overshoot."""
    claim = (
        sa.update(VoiceQuotaCounter)
        .where(
            VoiceQuotaCounter.org_id == org_id,
            VoiceQuotaCounter.bucket == bucket,
            VoiceQuotaCounter.count < cap,
        )
        .values(count=VoiceQuotaCounter.count + 1)
    )
    if rowcount(await session.execute(claim)) == 1:
        return True
    existing = (
        await session.execute(
            sa.select(VoiceQuotaCounter.count).where(
                VoiceQuotaCounter.org_id == org_id, VoiceQuotaCounter.bucket == bucket
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return False  # row exists and is at the cap
    try:
        async with session.begin_nested():
            session.add(VoiceQuotaCounter(org_id=org_id, bucket=bucket, count=1))
    except IntegrityError:
        # Another delivery created the row first. Retry the conditional UPDATE once.
        return rowcount(await session.execute(claim)) == 1
    return True
