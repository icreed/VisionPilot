"""Scheduled background work.

Retries live here, on a timer reading the database, rather than as in-process timers. An
in-memory retry vanishes with the process; a row with ``next_attempt_at`` survives a crash, a
deploy, and a scale-down, and any replica can pick it up.
"""

from __future__ import annotations

import functools
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import selectinload
from visionpilot_core.enums import DeliveryStatus, HeldStatus
from visionpilot_core.telemetry import span

from ..db import rowcount, session_scope
from ..models import (
    ActionDelivery,
    ConnectorClip,
    Event,
    EventMedia,
    HeldNotification,
    OneTimeToken,
    Organization,
    TriggerAction,
)
from . import (
    alarm_monitoring,
    compliance,
    connectors,
    costs,
    evaluation,
    feedback_learning,
    incidents,
    metering,
    oncall,
    semantic_search,
    webhooks,
)
from .storage import Storage

log = logging.getLogger(__name__)


def traced(
    fn: Callable[[], Awaitable[None]], name: str | None = None
) -> Callable[[], Awaitable[None]]:
    """Run a sweep inside a ``sweep.<name>`` span. A no-op wrapper while tracing is off."""
    label = f"sweep.{name or fn.__name__}"

    @functools.wraps(fn)
    async def run() -> None:
        with span(label):
            await fn()

    return run


class Sweeps:
    """Registered on an APScheduler instance by ``lifespan``."""

    def __init__(
        self,
        orchestrator,
        storage: Storage | None = None,
        devices=None,  # noqa: ANN001
        broker_sync=None,  # noqa: ANN001
        dispatcher=None,  # noqa: ANN001
        camera_health=None,  # noqa: ANN001
        accounting=None,  # noqa: ANN001
        redis=None,  # noqa: ANN001
        email=None,  # noqa: ANN001
        flags=None,  # noqa: ANN001
    ) -> None:
        self.flags = flags
        self.email = email
        self.accounting = accounting
        self.redis = redis
        self.broker_sync = broker_sync
        self.dispatcher = dispatcher
        self.camera_health = camera_health
        self.orchestrator = orchestrator
        self.storage = storage
        self.devices = devices
        # Guards against a slow sweep overlapping its next tick.
        self._running: set[str] = set()

    def _claim(self, name: str) -> bool:
        if name in self._running:
            return False
        self._running.add(name)
        return True

    def _release(self, name: str) -> None:
        self._running.discard(name)

    # ------------------------------------------------------------------ retries

    async def retry_due_deliveries(self) -> None:
        """Every 30s: send anything due."""
        if not self._claim("retry"):
            return
        try:
            async with session_scope() as session:
                due = (
                    (
                        await session.execute(
                            sa.select(ActionDelivery.id)
                            .where(
                                ActionDelivery.status == DeliveryStatus.PENDING,
                                sa.or_(
                                    ActionDelivery.next_attempt_at <= datetime.now(UTC),
                                    # Planned but never attempted — the common case after a
                                    # crash between the plan and execute phases.
                                    sa.and_(
                                        ActionDelivery.next_attempt_at.is_(None),
                                        ActionDelivery.attempts == 0,
                                    ),
                                ),
                            )
                            # Bounded so one backlog burst cannot monopolise the worker.
                            .order_by(ActionDelivery.created_at.asc())
                            .limit(100)
                        )
                    )
                    .scalars()
                    .all()
                )

            if not due:
                return
            log.info("retrying %d pending delivery(ies)", len(due))

            for delivery_id in due:
                async with session_scope() as session:
                    await self.orchestrator.execute_delivery(session, delivery_id)
        except Exception as exc:  # noqa: BLE001
            log.error("retry sweep failed: %s", exc)
        finally:
            self._release("retry")

    # ------------------------------------------------------------------ escalation

    async def escalate_unacknowledged(self) -> None:
        """Every minute: move an unacknowledged alert to the next action in the chain.

        This is what turns "we sent an SMS" into "somebody actually responded", which for a fall
        alert is the entire value of the product.
        """
        if not self._claim("escalate"):
            return
        try:
            now = datetime.now(UTC)

            async with session_scope() as session:
                candidates = (
                    (
                        await session.execute(
                            sa.select(ActionDelivery)
                            .join(
                                TriggerAction,
                                TriggerAction.id == ActionDelivery.trigger_action_id,
                            )
                            .where(
                                ActionDelivery.status == DeliveryStatus.SENT,
                                ActionDelivery.acked_at.is_(None),
                                ActionDelivery.sent_at.is_not(None),
                                TriggerAction.escalate_after_seconds.is_not(None),
                            )
                            .options(selectinload(ActionDelivery.trigger_action))
                            .limit(100)
                        )
                    )
                    .scalars()
                    .all()
                )

                to_escalate: list[str] = []

                for delivery in candidates:
                    action = delivery.trigger_action
                    window = action.escalate_after_seconds
                    sent_at = delivery.sent_at
                    if window is None or sent_at is None:
                        continue
                    if sent_at.tzinfo is None:
                        sent_at = sent_at.replace(tzinfo=UTC)
                    if now - sent_at < timedelta(seconds=window):
                        continue

                    next_action = (
                        await session.execute(
                            sa.select(TriggerAction)
                            .where(
                                TriggerAction.trigger_id == action.trigger_id,
                                TriggerAction.position > action.position,
                                TriggerAction.enabled.is_(True),
                            )
                            .order_by(TriggerAction.position.asc())
                            .limit(1)
                        )
                    ).scalar_one_or_none()

                    if next_action is None:
                        continue

                    # Already escalated to this action for this event? Skip, or the sweep
                    # re-escalates every minute forever.
                    already = (
                        await session.execute(
                            sa.select(ActionDelivery.id).where(
                                ActionDelivery.event_id == delivery.event_id,
                                ActionDelivery.trigger_action_id == next_action.id,
                            )
                        )
                    ).scalar_one_or_none()
                    if already is not None:
                        continue

                    log.warning(
                        "escalating event %s: %s unacknowledged after %ds, escalating to %s",
                        delivery.event_id,
                        action.type.value,
                        window,
                        next_action.type.value,
                    )
                    to_escalate.append(delivery.event_id)

            for event_id in dict.fromkeys(to_escalate):
                async with session_scope() as session:
                    await self.orchestrator.plan_deliveries(session, event_id)
                async with session_scope() as session:
                    await self.orchestrator.execute_pending(session, event_id)
        except Exception as exc:  # noqa: BLE001
            log.error("escalation sweep failed: %s", exc)
        finally:
            self._release("escalate")

    # ------------------------------------------------------------------ notifications

    async def escalate_oncall_pages(self) -> None:
        """Every 30s: move unacknowledged on-call pages to the next tier."""
        if self.dispatcher is None or not self._claim("oncall"):
            return
        try:
            for _ in range(10):
                async with session_scope() as session:
                    moved = await oncall.escalate_due(session, self.dispatcher)
                if moved < oncall.ESCALATION_BATCH:
                    break
        except Exception as exc:  # noqa: BLE001
            log.error("on-call escalation sweep failed: %s", exc)
        finally:
            self._release("oncall")

    async def release_held_notifications(self) -> None:
        """Every minute: send alerts that quiet hours were holding, in bounded batches."""
        if self.dispatcher is None or not self._claim("held"):
            return
        try:
            for _ in range(10):
                async with session_scope() as session:
                    due = (
                        await session.execute(
                            sa.select(sa.func.count())
                            .select_from(HeldNotification)
                            .where(
                                HeldNotification.status == HeldStatus.HELD,
                                HeldNotification.release_at <= datetime.now(UTC),
                            )
                        )
                    ).scalar_one()
                    if not due:
                        break
                    await self.dispatcher.release_held(session)
        except Exception as exc:  # noqa: BLE001
            log.error("held notification sweep failed: %s", exc)
        finally:
            self._release("held")

    async def sweep_camera_offline(self) -> None:
        """Every minute: mark cameras with no recent frames offline and alert once."""
        if self.camera_health is None or not self._claim("camera-offline"):
            return
        try:
            for _ in range(10):
                async with session_scope() as session:
                    offline, recovered = await self.camera_health.sweep_offline(session)
                if offline < 200 and recovered < 200:
                    break
        except Exception as exc:  # noqa: BLE001
            log.error("camera offline sweep failed: %s", exc)
        finally:
            self._release("camera-offline")

    # ------------------------------------------------------------------ devices

    async def mark_stale_devices(self) -> None:
        """Every 30s: a device silent for three heartbeats is offline and its commands fail."""
        if self.devices is None or not self._claim("presence"):
            return
        try:
            count = await self.devices.mark_stale_devices()
            if count:
                log.warning("presence sweep: %d device(s) went offline", count)
        except Exception as exc:  # noqa: BLE001
            log.error("presence sweep failed: %s", exc)
        finally:
            self._release("presence")

    async def sync_broker(self) -> None:
        """Every 10s: rewrite and reload the broker files when a claim, rotate or revoke asked."""
        if self.broker_sync is None or not self._claim("broker-sync"):
            return
        try:
            result = await self.broker_sync.run_if_due()
            if result is not None and result.changed:
                log.info(
                    "broker sync: %d device(s), verified=%s, reloaded=%s",
                    result.devices,
                    result.verified,
                    result.reloaded,
                )
        except Exception as exc:  # noqa: BLE001
            log.error("broker sync failed: %s", exc)
        finally:
            self._release("broker-sync")

    async def revert_third_party_devices(self) -> None:
        """Every 15s: switch off third-party devices whose platform-side on-time ran out."""
        if self.devices is None or not self._claim("auto-off"):
            return
        try:
            await self.devices.revert_third_party()
        except Exception as exc:  # noqa: BLE001
            log.error("auto-off sweep failed: %s", exc)
        finally:
            self._release("auto-off")

    # ------------------------------------------------------------------ retention

    async def reap_expired_media(self) -> None:
        """Hourly: delete footage past its retention date.

        A compliance obligation, not housekeeping: a tenant promising 30-day retention must
        actually stop holding video on day 31, and unbounded clip storage is also the
        fastest-growing line on the hosting bill.

        Objects are deleted before their rows, and only what the object store confirmed. A crash
        between the two leaves an orphaned row that the next sweep retries — the safe direction,
        since the opposite order loses the pointer to a file that still exists.
        """
        if not self._claim("media"):
            return
        try:
            async with session_scope() as session:
                expired = (
                    (
                        await session.execute(
                            sa.select(EventMedia.id, EventMedia.storage_key)
                            .join(Event, Event.id == EventMedia.event_id)
                            .where(
                                EventMedia.expires_at <= datetime.now(UTC),
                                EventMedia.storage_key.is_not(None),
                                # A legal hold freezes the org's media until it is released.
                                Event.org_id.not_in(compliance.held_orgs_subquery()),
                            )
                            .limit(1000)
                        )
                    )
                    .tuples()
                    .all()
                )

            async with session_scope() as session:
                expired_clips = (
                    (
                        await session.execute(
                            sa.select(ConnectorClip.id, ConnectorClip.storage_key)
                            .where(
                                ConnectorClip.expires_at <= datetime.now(UTC),
                                ConnectorClip.org_id.not_in(compliance.held_orgs_subquery()),
                            )
                            .limit(1000)
                        )
                    )
                    .tuples()
                    .all()
                )
            if expired_clips:
                clip_keys = [key for _, key in expired_clips]
                confirmed = await self.storage.delete_objects(clip_keys) if self.storage else 0
                # Rows go only when the store confirmed every object, else the next sweep retries.
                if confirmed >= len(clip_keys):
                    async with session_scope() as session:
                        await session.execute(
                            sa.delete(ConnectorClip).where(
                                ConnectorClip.id.in_([cid for cid, _ in expired_clips])
                            )
                        )
                log.info("retention sweep: removed %d connector clip(s)", confirmed)

            if not expired:
                return

            keys = [key for _, key in expired if key]
            deleted = await self.storage.delete_objects(keys) if self.storage else 0

            async with session_scope() as session:
                await session.execute(
                    sa.delete(EventMedia).where(EventMedia.id.in_([mid for mid, _ in expired]))
                )

            log.info(
                "retention sweep: removed %d/%d object(s) and %d media row(s)",
                deleted,
                len(keys),
                len(expired),
            )
        except Exception as exc:  # noqa: BLE001
            log.error("retention sweep failed: %s", exc)
        finally:
            self._release("media")

    async def prune_account_tokens(self) -> None:
        """Daily: delete account tokens a week past expiry, in bounded batches.

        Uses ``ix_ott_expires``. Spent and expired tokens are useless but accumulate with every
        invite, reset and verification email.
        """
        if not self._claim("account-tokens"):
            return
        try:
            cutoff = datetime.now(UTC) - timedelta(days=7)
            for _ in range(100):
                async with session_scope() as session:
                    ids = (
                        (
                            await session.execute(
                                sa.select(OneTimeToken.id)
                                .where(OneTimeToken.expires_at < cutoff)
                                .limit(1000)
                            )
                        )
                        .scalars()
                        .all()
                    )
                    if not ids:
                        break
                    await session.execute(sa.delete(OneTimeToken).where(OneTimeToken.id.in_(ids)))
        except Exception as exc:  # noqa: BLE001
            log.error("account token prune failed: %s", exc)
        finally:
            self._release("account-tokens")

    async def reap_expired_events(self) -> None:
        """Daily: prune event metadata past the tenant's longer event retention."""
        if not self._claim("events"):
            return
        try:
            async with session_scope() as session:
                orgs = (
                    (
                        await session.execute(
                            sa.select(Organization.id, Organization.event_retention_days).where(
                                Organization.id.not_in(compliance.held_orgs_subquery())
                            )
                        )
                    )
                    .tuples()
                    .all()
                )

                for org_id, days in orgs:
                    cutoff = datetime.now(UTC) - timedelta(days=days)
                    result = await session.execute(
                        sa.delete(Event).where(Event.org_id == org_id, Event.detected_at < cutoff)
                    )
                    pruned = rowcount(result)
                    if pruned:
                        log.info(
                            "pruned %d event(s) older than %dd for org %s",
                            pruned,
                            days,
                            org_id,
                        )
        except Exception as exc:  # noqa: BLE001
            log.error("event retention sweep failed: %s", exc)
        finally:
            self._release("events")

    # ------------------------------------------------------------------ public API, compliance

    async def deliver_webhooks(self) -> None:
        """Every 15s: send due outbound webhooks (first attempts and backoff retries)."""
        if not self._claim("webhooks"):
            return
        try:
            await webhooks.deliver_due(webhooks.https_sender)
        except Exception as exc:  # noqa: BLE001
            log.error("webhook sweep failed: %s", exc)
        finally:
            self._release("webhooks")

    async def deliver_alarm_forwards(self) -> None:
        """Every 15s: send due alarm-monitoring forwards, or cancel them when switched off."""
        if self.flags is None or not self._claim("alarm-forwards"):
            return
        try:
            await alarm_monitoring.deliver_due(
                webhooks.https_sender, alarm_monitoring.make_gate(self.flags)
            )
        except Exception as exc:  # noqa: BLE001
            log.error("alarm forward sweep failed: %s", exc)
        finally:
            self._release("alarm-forwards")

    async def prune_webhook_log(self) -> None:
        """Daily: drop finished deliveries past the log retention."""
        if not self._claim("webhook-prune"):
            return
        try:
            await webhooks.prune_log()
        except Exception as exc:  # noqa: BLE001
            log.error("webhook log prune failed: %s", exc)
        finally:
            self._release("webhook-prune")

    async def prune_fewshot_examples(self) -> None:
        """Daily: drop few-shot examples whose event was removed by retention."""
        if not self._claim("fewshot-prune"):
            return
        try:
            async with session_scope() as session:
                removed = await feedback_learning.prune_orphan_examples(session)
                if removed:
                    log.info("pruned %d orphan few-shot example(s)", removed)
                embeddings = await semantic_search.prune_orphans(session)
                if embeddings:
                    log.info("pruned %d orphan embedding(s)", embeddings)
                runs = await evaluation.prune_runs(session)
                if runs:
                    log.info("pruned %d expired evaluation run(s)", runs)
                closed = await incidents.prune_closed(session)
                if closed:
                    log.info("pruned %d expired incident(s)", closed)
                forwards = await alarm_monitoring.prune_forwards(session)
                if forwards:
                    log.info("pruned %d expired alarm forward record(s)", forwards)
        except Exception as exc:  # noqa: BLE001
            log.error("few-shot prune failed: %s", exc)
        finally:
            self._release("fewshot-prune")

    async def index_embeddings(self) -> None:
        """Every 5 minutes: embed new events for organisations with semantic search on."""
        if not self._claim("embed-index"):
            return
        try:
            provider = semantic_search.get_provider()
            after = ""
            while True:
                async with session_scope() as session:
                    org_ids = (
                        (
                            await session.execute(
                                sa.select(Organization.id)
                                .where(Organization.id > after)
                                .order_by(Organization.id)
                                .limit(200)
                            )
                        )
                        .scalars()
                        .all()
                    )
                if not org_ids:
                    break
                after = org_ids[-1]
                for org_id in org_ids:
                    await self._index_one(org_id, provider)
        except Exception as exc:  # noqa: BLE001
            log.error("embedding index sweep failed: %s", exc)
        finally:
            self._release("embed-index")

    async def _index_one(self, org_id: str, provider) -> None:  # noqa: ANN001
        accounting = self.accounting
        if accounting is None:
            return
        try:
            async with session_scope() as session:
                if not await accounting.gate.enabled(session, org_id, semantic_search.FLAG):
                    return
                await semantic_search.index_org(
                    session,
                    org_id,
                    provider,
                    meter=accounting.meter,
                    quotas=accounting.quotas,
                )
        except Exception as exc:  # noqa: BLE001
            log.warning("embedding index failed for %s: %s", org_id, exc)

    async def prune_discoveries(self) -> None:
        """Hourly: expire unanswered connector scans and drop finished ones after a day."""
        if not self._claim("discovery-prune"):
            return
        try:
            async with session_scope() as session:
                await connectors.prune_discoveries(session)
        except Exception as exc:  # noqa: BLE001
            log.error("discovery prune failed: %s", exc)
        finally:
            self._release("discovery-prune")

    async def prune_costs(self) -> None:
        """Daily: drop model cost rows past the cost retention."""
        if not self._claim("cost-prune"):
            return
        try:
            await costs.prune_costs()
        except Exception as exc:  # noqa: BLE001
            log.error("cost prune failed: %s", exc)
        finally:
            self._release("cost-prune")

    async def run_exports(self) -> None:
        """Every 30s: build pending tenant export packages."""
        if self.storage is None or not self._claim("exports"):
            return
        try:
            await compliance.process_exports(self.storage)
        except Exception as exc:  # noqa: BLE001
            log.error("export sweep failed: %s", exc)
        finally:
            self._release("exports")

    async def expire_exports(self) -> None:
        """Hourly: delete export packages past their lifetime."""
        if self.storage is None or not self._claim("export-expiry"):
            return
        try:
            await compliance.expire_exports(self.storage)
        except Exception as exc:  # noqa: BLE001
            log.error("export expiry failed: %s", exc)
        finally:
            self._release("export-expiry")

    async def run_deletions(self) -> None:
        """Every 10 minutes: hard delete organisations whose grace period has ended."""
        if self.storage is None or not self._claim("deletions"):
            return
        try:
            await compliance.process_deletions(self.storage, self.email)
        except Exception as exc:  # noqa: BLE001
            log.error("deletion sweep failed: %s", exc)
        finally:
            self._release("deletions")

    # ------------------------------------------------------------------ metering

    async def flush_usage(self) -> None:
        """Every few seconds: write buffered usage counters in one batch."""
        if self.accounting is None or not self._claim("meter-flush"):
            return
        try:
            async with session_scope() as session:
                await self.accounting.flush(session, self.redis)
        except Exception as exc:  # noqa: BLE001
            log.error("usage flush failed: %s", exc)
        finally:
            self._release("meter-flush")

    async def snapshot_usage_gauges(self) -> None:
        """Every 15 minutes: refresh the camera and storage gauges from live tables."""
        if self.accounting is None or not self._claim("meter-gauges"):
            return
        try:
            async with session_scope() as session:
                written = await metering.snapshot_gauges(session)
            log.debug("usage gauges refreshed: %d counters", written)
        except Exception as exc:  # noqa: BLE001
            log.error("usage gauge snapshot failed: %s", exc)
        finally:
            self._release("meter-gauges")

    async def ensure_usage_partitions(self) -> None:
        """Monthly: create the next months' ``usage_meter`` partitions (Postgres only)."""
        if not self._claim("meter-partitions"):
            return
        try:
            async with session_scope() as session:
                if session.get_bind().dialect.name != "postgresql":
                    return
                now = datetime.now(UTC)
                for statement in metering.safe_partition_statements(now.year, now.month, 14):
                    await session.execute(sa.text(statement))
        except Exception as exc:  # noqa: BLE001
            log.error("usage partition maintenance failed: %s", exc)
        finally:
            self._release("meter-partitions")
