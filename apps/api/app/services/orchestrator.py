"""Turns a confirmed Event into deliveries.

Two-phase on purpose:

  1. **plan** — create one ActionDelivery row per (action, target) with a unique idempotency key
  2. **execute** — send each row, recording attempts and backoff

Persisting before sending is what makes at-least-once delivery safe. If the process dies between
the phases, the retry sweep finds PENDING rows and resumes; if it dies mid-send, the unique key
stops the resumed attempt from duplicating a message that already went out.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from visionpilot_core.actions import (
    ActionContext,
    UnknownActionError,
    is_dry_run,
    require_action_handler,
    requires_human_confirmation,
)
from visionpilot_core.constants import CLIP_URL_TTL_SECONDS, SIGNED_URL_TTL_SECONDS
from visionpilot_core.dedup import backoff_delay_seconds, build_idempotency_key
from visionpilot_core.enums import ActionType, DeliveryStatus, MediaKind, MediaStatus
from visionpilot_core.presets import get_preset
from visionpilot_core.telemetry import ACTION_OUTCOMES

from ..config import get_settings
from ..db import rowcount
from ..models import ActionDelivery, Event, Trigger
from . import audit, devices
from .metering import ACTIONS as ACTIONS_METRIC
from .notifications import AlertMessage, DeliveryGate, severity_for_preset
from .storage import Storage

log = logging.getLogger(__name__)


class ActionOrchestrator:
    def __init__(self, storage: Storage | None = None, gate: DeliveryGate | None = None) -> None:
        self.storage = storage
        #: Applies per-user channel preferences and quiet hours. Set at startup; ``None`` means
        #: every delivery goes straight to its handler.
        self.gate = gate
        #: ``Accounting`` (quota check and action metering). ``None`` means no limits apply.
        self.accounting: Any = None

    # ------------------------------------------------------------------ phase 1

    async def plan_deliveries(self, session: AsyncSession, event_id: str) -> int:
        """Expand a confirmed event into delivery rows. Safe to call more than once."""
        event = (
            await session.execute(
                sa.select(Event)
                .where(Event.id == event_id)
                .options(selectinload(Event.trigger).selectinload(Trigger.actions))
            )
        ).scalar_one_or_none()

        if event is None:
            log.warning("plan_deliveries: event %s disappeared", event_id)
            return 0

        rows: list[dict] = []

        if self.accounting is not None:
            decision = await self.accounting.quotas.check(session, event.org_id, ACTIONS_METRIC)
            if decision is not None and decision.state == "blocked":
                # Hard limit: the event is still recorded and visible, but nothing is sent.
                log.warning(
                    "actions quota reached for org %s; event %s not dispatched",
                    event.org_id,
                    event_id,
                )
                return 0

        actions_by_id = {a.id: a.type.value for a in event.trigger.actions}

        for action in sorted(event.trigger.actions, key=lambda a: a.position):
            if not action.enabled:
                continue

            try:
                handler = require_action_handler(action.type)
            except UnknownActionError:
                # Registered in the schema but not implemented yet. Skip rather than fail the
                # whole event — the other actions must still fire.
                log.warning(
                    "no handler for action type %s (action %s); skipping",
                    action.type,
                    action.id,
                )
                continue

            try:
                config = handler.parse_config(action.config)
                targets = handler.resolve_targets(config)
            except Exception as exc:  # noqa: BLE001
                log.error("action %s has invalid config; skipping: %s", action.id, exc)
                continue

            # Anything hard to reverse waits for a human. This is the enforcement point for the
            # tier policy — not the UI, which can be bypassed.
            action_needs_confirmation = requires_human_confirmation(action.tier)

            for target in targets:
                needs_confirmation = action_needs_confirmation
                if action.type is ActionType.RELAY and not needs_confirmation:
                    # A single device can demand a human even for an otherwise PHYSICAL action,
                    # so a strobe fires on its own and a door lock on the same handler does not.
                    needs_confirmation = requires_human_confirmation(
                        action.tier,
                        await devices.device_requires_confirmation(session, event.org_id, target),
                    )
                rows.append(
                    {
                        "event_id": event_id,
                        "trigger_action_id": action.id,
                        "target": target,
                        "idempotency_key": build_idempotency_key(event_id, action.id, target),
                        "status": (
                            DeliveryStatus.AWAITING_CONFIRMATION
                            if needs_confirmation
                            else DeliveryStatus.PENDING
                        ),
                    }
                )

        if not rows:
            return 0

        planned: dict[str, int] = {}

        # Insert one at a time, tolerating the unique-key collision. Replanning the same event
        # is then a no-op, which is what lets the event consumer be safely at-least-once.
        inserted = 0
        for row in rows:
            exists = (
                await session.execute(
                    sa.select(ActionDelivery.id).where(
                        ActionDelivery.idempotency_key == row["idempotency_key"]
                    )
                )
            ).scalar_one_or_none()
            if exists is not None:
                continue
            session.add(ActionDelivery(**row))
            inserted += 1
            channel = actions_by_id.get(row["trigger_action_id"], "UNKNOWN")
            planned[channel] = planned.get(channel, 0) + 1

        await session.flush()

        if self.accounting is not None and planned:
            await self.accounting.record_actions(session, event.org_id, planned)

        if inserted:
            log.info("planned %d delivery(ies) for event %s", inserted, event_id)
        return inserted

    # ------------------------------------------------------------------ phase 2

    async def execute_pending(self, session: AsyncSession, event_id: str) -> None:
        """Send everything currently due for this event."""
        ids = (
            (
                await session.execute(
                    sa.select(ActionDelivery.id).where(
                        ActionDelivery.event_id == event_id,
                        ActionDelivery.status == DeliveryStatus.PENDING,
                    )
                )
            )
            .scalars()
            .all()
        )
        for delivery_id in ids:
            await self.execute_delivery(session, delivery_id)

    async def execute_delivery(self, session: AsyncSession, delivery_id: str) -> None:
        """Send one delivery.

        Claims the row with a conditional UPDATE filtered on the current attempt count, so two
        workers racing the same delivery cannot both proceed — the loser updates zero rows and
        returns.
        """
        delivery = (
            await session.execute(
                sa.select(ActionDelivery)
                .where(ActionDelivery.id == delivery_id)
                .options(
                    selectinload(ActionDelivery.trigger_action),
                    selectinload(ActionDelivery.event).selectinload(Event.trigger),
                    selectinload(ActionDelivery.event).selectinload(Event.source),
                    selectinload(ActionDelivery.event).selectinload(Event.media),
                )
            )
        ).scalar_one_or_none()

        if delivery is None or delivery.status is not DeliveryStatus.PENDING:
            return

        if delivery.attempts >= delivery.max_attempts:
            delivery.status = DeliveryStatus.FAILED
            delivery.error = "Maximum attempts exhausted"
            await session.flush()
            return

        if self.gate is not None and await self._gated(session, delivery):
            return

        claimed = await session.execute(
            sa.update(ActionDelivery)
            .where(
                ActionDelivery.id == delivery_id,
                ActionDelivery.status == DeliveryStatus.PENDING,
                ActionDelivery.attempts == delivery.attempts,
            )
            .values(attempts=delivery.attempts + 1, next_attempt_at=None)
        )
        if rowcount(claimed) == 0:
            return  # another worker took it

        attempts = delivery.attempts + 1
        action = delivery.trigger_action

        try:
            handler = require_action_handler(action.type)
        except UnknownActionError:
            delivery.status = DeliveryStatus.FAILED
            delivery.error = f"No handler for {action.type.value}"
            await session.flush()
            ACTION_OUTCOMES.inc(action=action.type.value, status=delivery.status.value)
            return

        ctx = await self._build_context(delivery.event, action)

        try:
            config = handler.parse_config(action.config)
            result = await handler.execute(ctx, config, delivery.target, dry_run=is_dry_run())
        except Exception as exc:  # noqa: BLE001 - provider code is not ours
            exhausted = attempts >= delivery.max_attempts
            delivery.status = DeliveryStatus.FAILED if exhausted else DeliveryStatus.PENDING
            delivery.error = f"{type(exc).__name__}: {exc}"[:500]
            delivery.next_attempt_at = (
                None
                if exhausted
                else datetime.now(UTC) + timedelta(seconds=backoff_delay_seconds(attempts))
            )
            await session.flush()
            ACTION_OUTCOMES.inc(action=action.type.value, status=delivery.status.value)
            log.error("delivery %s raised: %s", delivery_id, exc)
            return

        if result.ok:
            # DELIVERED only when the far end confirmed the effect (a device ack with a
            # matching state). A message provider can only ever claim SENT.
            delivery.status = DeliveryStatus.DELIVERED if result.delivered else DeliveryStatus.SENT
            delivery.sent_at = datetime.now(UTC)
            delivery.provider_message_id = result.provider_message_id
            delivery.error = None
            await session.flush()
            ACTION_OUTCOMES.inc(action=action.type.value, status=delivery.status.value)
            return

        exhausted = attempts >= delivery.max_attempts
        permanent = not result.retryable

        delivery.status = (
            DeliveryStatus.FAILED if (permanent or exhausted) else DeliveryStatus.PENDING
        )
        delivery.error = (result.error or "Unknown provider error")[:500]
        delivery.next_attempt_at = (
            None
            if (permanent or exhausted)
            else datetime.now(UTC) + timedelta(seconds=backoff_delay_seconds(attempts))
        )
        await session.flush()
        ACTION_OUTCOMES.inc(action=action.type.value, status=delivery.status.value)

        log.warning(
            "delivery %s (%s -> %s) failed: %s%s",
            delivery_id,
            action.type.value,
            delivery.target,
            result.error,
            " [permanent]" if permanent else f" [retry {attempts}/{delivery.max_attempts}]",
        )

    async def _gated(self, session: AsyncSession, delivery: ActionDelivery) -> bool:
        """Apply the recipient's preferences. True when the delivery must not be sent now.

        A held delivery stays PENDING with ``next_attempt_at`` at the end of quiet hours, so the
        retry sweep sends it then and the hold survives a restart. It does not use an attempt.
        """
        assert self.gate is not None
        event = delivery.event
        action = delivery.trigger_action
        try:
            verdict = await self.gate.check(
                session,
                org_id=event.org_id,
                action_type=action.type,
                target=delivery.target,
                severity=severity_for_preset(event.trigger.preset_id),
            )
        except Exception as exc:  # noqa: BLE001 - a preference lookup must not block an alert
            log.error("delivery gate failed for %s, sending anyway: %s", delivery.id, exc)
            return False
        if verdict.kind == "ALLOW":
            return False
        if verdict.kind == "HOLD":
            delivery.next_attempt_at = verdict.release_at
        elif verdict.kind == "DOWNGRADE":
            preset = get_preset(event.trigger.preset_id)
            sent = await self.gate.downgrade(
                verdict,
                AlertMessage(
                    severity_for_preset(event.trigger.preset_id),
                    f"{preset.label if preset else 'Detection'}: {event.source.name}",
                    event.summary,
                    f"/events/{event.id}",
                ),
            )
            delivery.status = DeliveryStatus.SENT if sent else DeliveryStatus.SUPPRESSED
            delivery.sent_at = datetime.now(UTC) if sent else None
            delivery.error = verdict.reason[:500]
        else:
            delivery.status = DeliveryStatus.SUPPRESSED
            delivery.error = verdict.reason[:500]
        await session.flush()
        return True

    # ------------------------------------------------------------------ human gates

    async def confirm_delivery(
        self,
        session: AsyncSession,
        delivery_id: str,
        *,
        user_id: str,
        org_id: str,
    ) -> bool:
        """Authorise a HIGH_CONSEQUENCE delivery and record who did it.

        The audit entry is the point of the whole tier mechanism: for a physical action there
        must always be a named person accountable.
        """
        delivery = (
            await session.execute(
                sa.select(ActionDelivery)
                .join(Event, Event.id == ActionDelivery.event_id)
                .where(
                    ActionDelivery.id == delivery_id,
                    ActionDelivery.status == DeliveryStatus.AWAITING_CONFIRMATION,
                    Event.org_id == org_id,
                )
                .options(selectinload(ActionDelivery.trigger_action))
            )
        ).scalar_one_or_none()

        if delivery is None:
            return False

        delivery.status = DeliveryStatus.PENDING
        delivery.confirmed_by_id = user_id
        delivery.confirmed_at = datetime.now(UTC)
        await session.flush()

        await audit.record(
            session,
            action="action.confirmed",
            target_type="action_delivery",
            target_id=delivery_id,
            org_id=org_id,
            actor_id=user_id,
            metadata={
                "actionType": delivery.trigger_action.type.value,
                "tier": delivery.trigger_action.tier.value,
                "target": delivery.target,
            },
        )

        await self.execute_delivery(session, delivery_id)
        return True

    async def acknowledge(self, session: AsyncSession, delivery_id: str) -> bool:
        """Record a recipient acknowledgement, which stops escalation."""
        result = await session.execute(
            sa.update(ActionDelivery)
            .where(
                ActionDelivery.id == delivery_id,
                ActionDelivery.acked_at.is_(None),
            )
            .values(status=DeliveryStatus.ACKED, acked_at=datetime.now(UTC))
        )
        return rowcount(result) > 0

    # ------------------------------------------------------------------ context

    async def _build_context(self, event: Event, action) -> ActionContext:  # noqa: ANN001
        settings = get_settings()

        def ready(kind: MediaKind):
            return next(
                (
                    m
                    for m in event.media
                    if m.kind is kind and m.status is MediaStatus.READY and m.storage_key
                ),
                None,
            )

        # Media URLs are signed on demand and short-lived, so an alert forwarded to a third
        # party does not become a permanent window into someone's premises.
        thumbnail_url = None
        if action.include_thumbnail and self.storage is not None:
            thumb = ready(MediaKind.THUMBNAIL) or ready(MediaKind.FRAME)
            if thumb is not None and thumb.storage_key:
                thumbnail_url = await self.storage.signed_get_url(
                    thumb.storage_key, SIGNED_URL_TTL_SECONDS
                )

        clip_url = None
        if action.include_clip and self.storage is not None:
            clip = ready(MediaKind.CLIP)
            if clip is not None and clip.storage_key:
                clip_url = await self.storage.signed_get_url(clip.storage_key, CLIP_URL_TTL_SECONDS)

        preset = get_preset(event.trigger.preset_id)

        return ActionContext(
            event_id=event.id,
            org_id=event.org_id,
            trigger_id=event.trigger.id,
            trigger_name=event.trigger.name,
            source_id=event.source.id,
            source_name=event.source.name,
            source_location=event.source.location,
            preset_label=preset.label if preset else "Detection",
            summary=event.summary,
            confidence=event.confidence,
            captured_at=event.captured_at,
            thumbnail_url=thumbnail_url,
            clip_url=clip_url,
            event_url=f"{settings.WEB_BASE_URL}/events/{event.id}",
            ack_url=None,
            timezone=event.source.timezone,
        )
