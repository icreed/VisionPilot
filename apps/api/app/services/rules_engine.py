"""Rules engine: arming modes, sensor inputs, rule evaluation and the evaluator worker.

Everything here is behind ``feature.rules_engine``. With the flag off for an organisation the
device gateway ignores sensor readings, the event consumer does not consult rules, and the worker
skips the organisation, so existing behaviour is unchanged.

Cost control for 500k users: the worker never scans every organisation. It reads the distinct
org ids that own an enabled rule or arming schedule, in keyset order and bounded batches, then
checks the flag per org. Facts are loaded per org with indexed, limited queries, and sensor and
event history is fetched only when a compiled expression says it needs it.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from visionpilot_core.devices.protocol import SensorReading
from visionpilot_core.enums import (
    ArmingMode,
    ArmingSource,
    EventStatus,
    PipelineStage,
    SensorKind,
)
from visionpilot_core.rules import (
    Compiled,
    EventFact,
    ExpressionError,
    Facts,
    SensorFact,
    parse_expression,
    rule_applies,
)

from ..db import rowcount, session_scope
from ..models import (
    ArmingSchedule,
    ArmingState,
    CameraSource,
    Event,
    Organization,
    Rule,
    RuleFiring,
    SensorHistory,
    SensorInput,
    Trigger,
)
from . import audit
from .flags import EvalContext, FlagService

log = logging.getLogger(__name__)

FLAG = "feature.rules_engine"

#: Per-organisation caps that keep every query on the hot path bounded.
MAX_RULES_PER_ORG = 100
MAX_RULES_PER_TRIGGER = 20
MAX_SENSORS_PER_ORG = 100
MAX_ARMING_SCHEDULES_PER_ORG = 20
MAX_FACT_EVENTS = 500
SENSOR_HISTORY_DAYS = 90
FIRING_HISTORY_DAYS = 90
WORKER_BATCH_ORGS = 200
PRUNE_BATCH = 1000
#: Batches removed per table per prune run, so retention can catch up after a busy period.
PRUNE_MAX_BATCHES = 20
#: A sensor that changes again within this many seconds still updates its state, but writes no
#: extra history row, so a flapping contact cannot grow the history table without bound.
SENSOR_HISTORY_MIN_GAP_SECONDS = 5
#: Seconds between evaluator ticks. main.py schedules the job with this value.
WORKER_TICK_SECONDS = 15
#: Lifetime of the cross-replica lease the evaluator takes each tick. It must stay below the tick
#: interval, so a lease that is not released (a crash) still expires before the next tick. A long
#: tick keeps the lease by renewing it before each org.
WORKER_LEASE_TTL_SECONDS = 10
assert WORKER_LEASE_TTL_SECONDS < WORKER_TICK_SECONDS


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


async def org_enabled(flags: FlagService, session: AsyncSession, org_id: str) -> bool:
    plan = (
        await session.execute(sa.select(Organization.plan).where(Organization.id == org_id))
    ).scalar_one_or_none()
    if plan is None:
        return False
    return await flags.is_enabled(session, FLAG, EvalContext(org_id=org_id, plan=plan))


def compile_rule(rule: Rule) -> Compiled | None:
    """Parse a stored rule. None means it no longer parses.

    A standalone rule that does not parse never fires. For rules attached to a trigger the caller
    lets the event pass, so a broken rule cannot suppress an alert (see ``gate_event``).
    """
    try:
        return parse_expression(rule.expression)
    except ExpressionError as exc:
        log.warning("rule %s has an invalid expression: %s", rule.id, exc)
        return None


# ---------------------------------------------------------------- arming


async def get_arming(session: AsyncSession, org_id: str) -> ArmingState:
    state = (
        await session.execute(sa.select(ArmingState).where(ArmingState.org_id == org_id))
    ).scalar_one_or_none()
    if state is None:
        state = ArmingState(org_id=org_id, mode=ArmingMode.HOME, changed_by_source=ArmingSource.APP)
        session.add(state)
        try:
            async with session.begin_nested():
                await session.flush()
        except sa.exc.IntegrityError:
            # Another writer created it first. Read theirs.
            state = (
                await session.execute(sa.select(ArmingState).where(ArmingState.org_id == org_id))
            ).scalar_one()
    return state


async def set_arming(
    session: AsyncSession,
    org_id: str,
    mode: ArmingMode,
    source: ArmingSource,
    *,
    actor_id: str | None = None,
    detail: dict[str, Any] | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
) -> tuple[ArmingState, bool]:
    """Change the arming mode and audit it. Returns the state and whether it changed.

    Every source goes through here so an app tap, a schedule and a device input are all
    recorded the same way, with the previous mode and who or what asked.
    """
    state = await get_arming(session, org_id)
    previous = state.mode
    if previous is mode:
        return state, False
    state.mode = mode
    state.changed_at = datetime.now(UTC)
    state.changed_by_source = source
    state.changed_by_id = actor_id
    await session.flush()
    await audit.record(
        session,
        action="arming.changed",
        target_type="arming",
        target_id=state.id,
        org_id=org_id,
        actor_id=actor_id if source is ArmingSource.APP else None,
        metadata={
            "from": previous.value,
            "to": mode.value,
            "source": source.value,
            **(detail or {}),
        },
        ip=ip,
        user_agent=user_agent,
    )
    return state, True


async def apply_arming_schedules(
    session: AsyncSession, org_id: str, now: datetime, org_tz: str
) -> bool:
    """Switch mode when a schedule window opens. Returns whether the mode changed.

    A schedule applies once per window: the matched schedule id is remembered, so a manual
    change made inside the window stays until the next window opens.
    """
    schedules = (
        (
            await session.execute(
                sa.select(ArmingSchedule)
                .where(ArmingSchedule.org_id == org_id, ArmingSchedule.enabled.is_(True))
                .order_by(ArmingSchedule.created_at, ArmingSchedule.id)
                .limit(MAX_ARMING_SCHEDULES_PER_ORG)
            )
        )
        .scalars()
        .all()
    )
    if not schedules:
        return False
    from visionpilot_core.contracts import Schedule
    from visionpilot_core.schedule import is_within_schedule

    matched = next(
        (
            s
            for s in schedules
            if is_within_schedule(Schedule.model_validate(s.schedule), now, org_tz)
        ),
        None,
    )
    state = await get_arming(session, org_id)
    matched_id = matched.id if matched else None
    if matched_id == state.last_schedule_id:
        return False
    state.last_schedule_id = matched_id
    if matched is None:
        await session.flush()
        return False
    _, changed = await set_arming(
        session,
        org_id,
        matched.mode,
        ArmingSource.SCHEDULE,
        detail={"scheduleId": matched.id, "scheduleName": matched.name},
    )
    return changed


# ---------------------------------------------------------------- sensors


async def ingest_sensor_readings(
    session: AsyncSession,
    flags: FlagService,
    *,
    org_id: str,
    device_id: str,
    readings: list[SensorReading],
    now: datetime | None = None,
) -> int:
    """Store sensor state reported by a device. Returns the number of state changes.

    Called by the device gateway for both transports (cloud broker and connector relay), after
    the report's signature and replay checks. Does nothing while the flag is off for the org.
    """
    if not readings or not await org_enabled(flags, session, org_id):
        return 0
    now = now or datetime.now(UTC)
    existing = {
        s.name: s
        for s in (
            await session.execute(
                sa.select(SensorInput).where(
                    SensorInput.org_id == org_id, SensorInput.device_id == device_id
                )
            )
        )
        .scalars()
        .all()
    }
    total = None
    changes = 0
    for reading in readings:
        sensor = existing.get(reading.name)
        if sensor is None:
            if total is None:
                total = (
                    await session.execute(
                        sa.select(sa.func.count())
                        .select_from(SensorInput)
                        .where(SensorInput.org_id == org_id)
                    )
                ).scalar_one()
            if total >= MAX_SENSORS_PER_ORG:
                log.warning(
                    "org %s reached the sensor input cap; ignoring %s", org_id, reading.name
                )
                continue
            total += 1
            sensor = SensorInput(
                org_id=org_id,
                device_id=device_id,
                name=reading.name,
                kind=SensorKind(reading.kind),
                active=False,
            )
            session.add(sensor)
            existing[reading.name] = sensor
            first = True
        else:
            first = False
        sensor.last_seen_at = now
        if first or sensor.active != reading.active:
            previous_change = _aware(sensor.last_changed_at)
            record_history = (
                first
                or previous_change is None
                or (now - previous_change).total_seconds() >= SENSOR_HISTORY_MIN_GAP_SECONDS
            )
            sensor.active = reading.active
            sensor.last_changed_at = now
            if reading.active:
                sensor.last_active_at = now
            await session.flush()
            latest = None
            if not record_history:
                latest = (
                    await session.execute(
                        sa.select(SensorHistory)
                        .where(SensorHistory.sensor_id == sensor.id)
                        .order_by(SensorHistory.at.desc(), SensorHistory.id.desc())
                        .limit(1)
                    )
                ).scalar_one_or_none()
            if latest is not None:
                # Inside the debounce gap: fold the change into the newest row, so history always
                # ends in the state the sensor really has without adding a row per flap.
                latest.active = reading.active
                latest.at = now
            else:
                session.add(
                    SensorHistory(sensor_id=sensor.id, org_id=org_id, active=reading.active, at=now)
                )
            changes += 1
            if reading.active and sensor.arming_mode_on_active is not None:
                await set_arming(
                    session,
                    org_id,
                    sensor.arming_mode_on_active,
                    ArmingSource.DEVICE,
                    actor_id=sensor.id,
                    detail={"deviceId": device_id, "sensor": sensor.name},
                )
    await session.flush()
    return changes


# ---------------------------------------------------------------- facts


async def load_facts(
    session: AsyncSession,
    org_id: str,
    compiled: list[Compiled],
    *,
    now: datetime,
    tz: str,
    arming_mode: str | None = None,
) -> Facts:
    """Load only what the given expressions need."""
    mode = arming_mode or (await get_arming(session, org_id)).mode.value
    facts = Facts(now=now, arming_mode=mode, tz=tz)
    if any(c.uses_sensors for c in compiled):
        rows = (
            (
                await session.execute(
                    sa.select(SensorInput)
                    .where(SensorInput.org_id == org_id)
                    .order_by(SensorInput.created_at, SensorInput.id)
                    .limit(MAX_SENSORS_PER_ORG)
                )
            )
            .scalars()
            .all()
        )
        facts.sensors = {
            s.name: SensorFact(s.kind.value, s.active, _aware(s.last_active_at)) for s in rows
        }
    window = max((c.window_seconds for c in compiled if c.uses_events), default=0)
    if window:
        rows2 = (
            await session.execute(
                sa.select(Event.detected_at, CameraSource.name, Trigger.preset_id)
                .join(CameraSource, CameraSource.id == Event.source_id)
                .join(Trigger, Trigger.id == Event.trigger_id)
                .where(
                    Event.org_id == org_id,
                    Event.status == EventStatus.CONFIRMED,
                    Event.detected_at >= now - timedelta(seconds=window),
                )
                .order_by(Event.detected_at.desc())
                .limit(MAX_FACT_EVENTS)
            )
        ).all()
        facts.events = [EventFact(name, preset, _aware(at) or now) for at, name, preset in rows2]
    return facts


# ---------------------------------------------------------------- event gate


@dataclass(frozen=True, slots=True)
class GateResult:
    allowed: bool
    boost: float = 0.0


async def gate_event(
    session: AsyncSession,
    flags: FlagService,
    *,
    org_id: str,
    trigger_id: str,
    preset_id: str,
    camera_name: str,
    zone_names: list[str],
    detections: list[tuple[str, float]],
    tz: str,
    now: datetime,
) -> GateResult:
    """Apply the rules attached to a trigger to an event the cascade just confirmed.

    No attached rules, or the flag off: the event passes untouched. With attached rules the event
    is kept only if at least one passes, and the strongest passing boost corroborates it.
    """
    rules = (
        (
            await session.execute(
                sa.select(Rule)
                .where(Rule.trigger_id == trigger_id, Rule.enabled.is_(True))
                .limit(MAX_RULES_PER_TRIGGER)
            )
        )
        .scalars()
        .all()
    )
    if not rules or not await org_enabled(flags, session, org_id):
        return GateResult(True)
    compiled = [(r, compile_rule(r)) for r in rules]
    usable = [(r, c) for r, c in compiled if c is not None]
    if len(usable) < len(compiled):
        # An attached rule is broken (for example after a vocabulary change). The rule set
        # cannot be judged as intended, and suppressing events on a partial set could silence a
        # real alert, so the event passes and the warning from compile_rule is the signal.
        return GateResult(True)
    facts = await load_facts(session, org_id, [c for _, c in usable], now=now, tz=tz)
    facts.camera_name = camera_name
    facts.preset_id = preset_id
    facts.zones = frozenset(zone_names)
    facts.detections = tuple(detections)
    # The event being gated counts as a recent event on its own camera.
    facts.events.append(EventFact(camera_name, preset_id, now))
    boost = None
    for rule, expr in usable:
        if rule_applies(expr, facts, modes=list(rule.modes or []), schedule=rule.schedule):
            boost = max(boost or 0.0, rule.confidence_boost)
    if boost is None:
        return GateResult(False)
    return GateResult(True, boost)


# ---------------------------------------------------------------- worker


class RulesWorker:
    """Periodic evaluator: arming schedules, standalone rules, history pruning."""

    def __init__(
        self,
        flags: FlagService,
        realtime=None,  # noqa: ANN001
        lease=None,  # noqa: ANN001
        release=None,  # noqa: ANN001
        renew=None,  # noqa: ANN001
        orchestrator=None,  # noqa: ANN001
    ) -> None:
        self.flags = flags
        self.realtime = realtime
        #: Runs the actions of a trigger when a standalone rule that names one fires.
        self.orchestrator = orchestrator
        #: Optional ``async (name) -> None`` that frees the lease once the tick is done.
        self.release = release
        #: Optional ``async (name, ttl_seconds) -> bool`` that extends the lease between orgs, so
        #: a tick longer than the TTL keeps it. False means it was lost and the tick stops.
        self.renew = renew
        #: Optional ``async (name, ttl_seconds) -> bool``. With several API replicas it makes
        #: exactly one of them evaluate per tick, so firings are not duplicated.
        self.lease = lease
        self._running = False
        #: Seconds between background renewals while a tick runs. Slow org work or event
        #: dispatch cannot outlive the TTL, since the heartbeat keeps extending it.
        self.heartbeat_seconds: float = WORKER_LEASE_TTL_SECONDS / 3
        self._lease_lost = False

    async def tick(self, now: datetime | None = None) -> dict[str, int]:
        if self._running:
            return {}
        if self.lease is not None:
            try:
                if not await self.lease("rules-evaluator", WORKER_LEASE_TTL_SECONDS):
                    return {}
            except Exception as exc:  # noqa: BLE001
                # Cannot tell whether another replica holds it. Skip rather than risk a double run.
                log.error("rules evaluator lease unavailable: %s", exc)
                return {}
        self._running = True
        self._lease_lost = False
        heartbeat = (
            asyncio.create_task(self._heartbeat())
            if self.lease is not None and self.renew is not None
            else None
        )
        try:
            return await self._tick(now or datetime.now(UTC))
        finally:
            self._running = False
            if heartbeat is not None:
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)
            if self.lease is not None and self.release is not None:
                try:
                    await self.release("rules-evaluator")
                except Exception as exc:  # noqa: BLE001
                    # The TTL expires it on its own, before the next tick.
                    log.warning("rules evaluator lease release failed: %s", exc)

    async def _org_ids(self, after: str | None) -> list[str]:
        async with session_scope() as session:
            rule_orgs = sa.select(Rule.org_id.label("org_id")).where(
                Rule.enabled.is_(True), Rule.trigger_id.is_(None)
            )
            sched_orgs = sa.select(ArmingSchedule.org_id.label("org_id")).where(
                ArmingSchedule.enabled.is_(True)
            )
            union = sa.union(rule_orgs, sched_orgs).subquery()
            query = sa.select(union.c.org_id).order_by(union.c.org_id).limit(WORKER_BATCH_ORGS)
            if after is not None:
                query = query.where(union.c.org_id > after)
            return list((await session.execute(query)).scalars().all())

    async def _tick(self, now: datetime) -> dict[str, int]:
        stats = {"orgs": 0, "skipped": 0, "mode_changes": 0, "firings": 0}
        after: str | None = None
        while True:
            org_ids = await self._org_ids(after)
            if not org_ids:
                break
            after = org_ids[-1]
            for org_id in org_ids:
                if not await self._renew_lease():
                    log.error("rules evaluator lease lost mid tick, stopping")
                    return stats
                dispatch: list[str] = []
                try:
                    async with session_scope() as session:
                        if not await org_enabled(self.flags, session, org_id):
                            stats["skipped"] += 1
                            continue
                        stats["orgs"] += 1
                        mode_changed, fired = await self.evaluate_org(
                            session, org_id, now, dispatch=dispatch
                        )
                        stats["mode_changes"] += int(mode_changed)
                        stats["firings"] += fired
                except Exception as exc:  # noqa: BLE001
                    log.error("rules evaluation failed for org %s: %s", org_id, exc)
                    continue
                await self.dispatch_events(dispatch)
            if len(org_ids) < WORKER_BATCH_ORGS:
                break
        return stats

    async def _heartbeat(self) -> None:
        """Renew the lease in the background until the tick ends or the lease is lost."""
        while True:
            await asyncio.sleep(self.heartbeat_seconds)
            if not await self._renew_lease():
                self._lease_lost = True
                return

    async def _renew_lease(self) -> bool:
        if self.lease is None or self.renew is None:
            return True
        if self._lease_lost:
            return False
        try:
            return bool(await self.renew("rules-evaluator", WORKER_LEASE_TTL_SECONDS))
        except Exception as exc:  # noqa: BLE001
            log.error("rules evaluator lease renew failed: %s", exc)
            return False

    async def dispatch_events(self, event_ids: list[str]) -> None:
        """Plan and send the deliveries of events created by standalone firings.

        Runs after the firing is committed, in the same two phases as the event consumer, so
        idempotency keys, tiers and human confirmation apply exactly as for a detection.
        """
        if not event_ids or self.orchestrator is None:
            return
        for event_id in event_ids:
            if not await self._renew_lease():
                log.error("rules evaluator lease lost during event dispatch, stopping")
                return
            try:
                async with session_scope() as session:
                    await self.orchestrator.plan_deliveries(session, event_id)
                async with session_scope() as session:
                    await self.orchestrator.execute_pending(session, event_id)
            except Exception as exc:  # noqa: BLE001
                log.error("rule actions failed for event %s: %s", event_id, exc)

    async def _action_event(
        self, session: AsyncSession, rule: Rule, now: datetime, arming_mode: str
    ) -> str | None:
        """Create the Event whose trigger actions a standalone firing runs.

        The event is real, so the orchestrator treats it like any detection. It is CONFIRMED, or
        SUPPRESSED (recorded, no actions) when the trigger's own cooldown has not elapsed since
        its last confirmed event, which shares the window with ordinary detections.
        """
        trigger = (
            await session.execute(
                sa.select(Trigger).where(
                    Trigger.id == rule.action_trigger_id, Trigger.org_id == rule.org_id
                )
            )
        ).scalar_one_or_none()
        if trigger is None or not trigger.enabled:
            return None
        dedup_key = hashlib.sha256(
            f"rule:{rule.id}:{int(now.timestamp() * 1000)}".encode()
        ).hexdigest()
        existing = (
            await session.execute(
                sa.select(Event.id).where(
                    Event.trigger_id == trigger.id, Event.dedup_key == dedup_key
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            return None
        claimed = True
        if trigger.cooldown_seconds > 0:
            last = (
                await session.execute(
                    sa.select(sa.func.max(Event.detected_at)).where(
                        Event.trigger_id == trigger.id,
                        Event.status == EventStatus.CONFIRMED,
                        Event.detected_at > now - timedelta(seconds=trigger.cooldown_seconds),
                    )
                )
            ).scalar_one_or_none()
            claimed = last is None
        event = Event(
            org_id=rule.org_id,
            source_id=trigger.source_id,
            trigger_id=trigger.id,
            status=EventStatus.CONFIRMED if claimed else EventStatus.SUPPRESSED,
            stage=PipelineStage.STAGE_0_MOTION,
            confidence=1.0,
            summary=f"Rule: {rule.name}"[:500],
            captured_at=now,
            detected_at=now,
            dedup_key=dedup_key,
            detections={"rule": {"id": rule.id, "name": rule.name, "armingMode": arming_mode}},
        )
        session.add(event)
        await session.flush()
        return event.id if claimed else None

    async def evaluate_org(
        self,
        session: AsyncSession,
        org_id: str,
        now: datetime,
        dispatch: list[str] | None = None,
    ) -> tuple[bool, int]:
        tz = (
            await session.execute(sa.select(Organization.timezone).where(Organization.id == org_id))
        ).scalar_one_or_none() or "UTC"
        changed = await apply_arming_schedules(session, org_id, now, tz)
        rules = (
            (
                await session.execute(
                    sa.select(Rule)
                    .where(
                        Rule.org_id == org_id,
                        Rule.enabled.is_(True),
                        Rule.trigger_id.is_(None),
                    )
                    .order_by(Rule.created_at, Rule.id)
                    .limit(MAX_RULES_PER_ORG)
                )
            )
            .scalars()
            .all()
        )
        usable = [(r, c) for r in rules if (c := compile_rule(r)) is not None]
        if not usable:
            return changed, 0
        facts = await load_facts(session, org_id, [c for _, c in usable], now=now, tz=tz)
        fired = 0
        for rule, expr in usable:
            result = rule_applies(expr, facts, modes=list(rule.modes or []), schedule=rule.schedule)
            last = _aware(rule.last_fired_at)
            cooled = last is None or (now - last).total_seconds() >= rule.cooldown_seconds
            if result and not rule.last_result and not cooled:
                # Still cooling down: keep the edge pending so the rule fires as soon as the
                # cooldown ends if the condition still holds, instead of missing the event.
                continue
            if result and not rule.last_result and cooled:
                session.add(
                    RuleFiring(
                        org_id=org_id, rule_id=rule.id, fired_at=now, arming_mode=facts.arming_mode
                    )
                )
                rule.last_fired_at = now
                fired += 1
                event_id = None
                if rule.action_trigger_id is not None:
                    event_id = await self._action_event(session, rule, now, facts.arming_mode)
                    if event_id is not None and dispatch is not None:
                        dispatch.append(event_id)
                await audit.record(
                    session,
                    action="rule.fired",
                    target_type="rule",
                    target_id=rule.id,
                    org_id=org_id,
                    metadata={
                        "mode": facts.arming_mode,
                        "actionTriggerId": rule.action_trigger_id,
                        "eventId": event_id,
                    },
                )
                if self.realtime is not None:
                    try:
                        await self.realtime.emit_rule_fired(
                            org_id, {"ruleId": rule.id, "name": rule.name}
                        )
                    except Exception as exc:  # noqa: BLE001
                        log.warning("rule firing push failed: %s", exc)
            rule.last_result = result
        await session.flush()
        return changed, fired

    async def prune(self, now: datetime | None = None) -> int:
        """Delete history past retention in bounded batches. Run hourly."""
        now = now or datetime.now(UTC)
        removed = 0
        async with session_scope() as session:
            for model, col, days in (
                (SensorHistory, SensorHistory.at, SENSOR_HISTORY_DAYS),
                (RuleFiring, RuleFiring.fired_at, FIRING_HISTORY_DAYS),
            ):
                for _ in range(PRUNE_MAX_BATCHES):
                    ids = (
                        (
                            await session.execute(
                                sa.select(model.id)
                                .where(col < now - timedelta(days=days))
                                .limit(PRUNE_BATCH)
                            )
                        )
                        .scalars()
                        .all()
                    )
                    if not ids:
                        break
                    result = await session.execute(sa.delete(model).where(model.id.in_(ids)))
                    removed += rowcount(result)
                    if len(ids) < PRUNE_BATCH:
                        break
        return removed
