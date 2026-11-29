"""Redis Stream consumers.

The event consumer is the heart of the system. Order of operations matters and is the whole
point of the class:

  1. interpret  — run the preset's rule over the raw stage output
  2. threshold  — drop anything under the trigger's confidence bar
  3. schedule   — re-check the active window (ingest pre-filters; we verify)
  4. dedup      — collapse a burst of frames into one Event
  5. cooldown   — atomically claim the suppression window
  6. persist    — Event plus media rows
  7. dispatch   — plan, then execute deliveries

Cooldown is claimed *after* dedup and *before* dispatch. Earlier would suppress the very frames
that establish the event; later would let each frame in a burst fire its own notifications.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import selectinload
from visionpilot_core import Bus
from visionpilot_core.constants import (
    ConsumerGroups,
    RedisKeys,
    StorageKeys,
    Streams,
)
from visionpilot_core.contracts import (
    CameraHealthReport,
    ClipReady,
    ClipRequest,
    InferenceResult,
    Schedule,
    SourceControl,
    StageResults,
    ZoneRef,
)
from visionpilot_core.dedup import build_dedup_key
from visionpilot_core.enums import EventStatus, MediaKind, MediaStatus
from visionpilot_core.presets import PresetContext, UnknownPresetError, require_preset
from visionpilot_core.schedule import is_within_schedule
from visionpilot_core.state import RedisPresetState
from visionpilot_core.telemetry import extract_trace_context, span

from ..config import get_settings
from ..db import session_scope
from ..models import Event, EventMedia, Trigger
from . import compliance, feedback_learning, rules_engine, webhooks
from .orgflags import OrgFlagGate

log = logging.getLogger(__name__)


class _Loop:
    """Shared consumer-loop scaffolding: naming, start/stop, backoff."""

    stream: str
    group: str
    name: str

    def __init__(self, bus: Bus) -> None:
        self.bus = bus
        self.consumer = f"{self.name}-{uuid.uuid4().hex[:8]}"
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        await self.bus.ensure_group(self.stream, self.group)
        self._stop.clear()
        self._task = asyncio.create_task(self._run(), name=self.consumer)
        log.info("%s started as %s", type(self).__name__, self.consumer)

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: B014
                pass

    async def _run(self) -> None:
        while not self._stop.is_set():
            try:
                messages = await self.bus.read_group(
                    self.stream, self.group, self.consumer, count=16, block_ms=5000
                )
                for message_id, fields in messages:
                    try:
                        with span(f"consume.{self.name}", parent=extract_trace_context(fields)):
                            await self.handle(fields)
                    except Exception as exc:  # noqa: BLE001
                        # Log and ack anyway. Leaving a malformed message unacked parks it in
                        # the pending list to be redelivered forever, so one poison payload
                        # would wedge the entire consumer group.
                        log.error("dropping message %s on %s: %s", message_id, self.stream, exc)
                    finally:
                        await self.bus.ack(self.stream, self.group, message_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.error("%s loop error: %s", type(self).__name__, exc)
                # Back off so a Redis outage does not become a hot spin loop.
                await asyncio.sleep(2)

    async def handle(self, fields: dict[str, str]) -> None:  # pragma: no cover
        raise NotImplementedError


class EventConsumer(_Loop):
    """Consumes raw cascade output and turns it into Events and deliveries."""

    name = "api-events"

    def __init__(
        self,
        bus: Bus,
        orchestrator,  # noqa: ANN001
        realtime=None,  # noqa: ANN001
        flags=None,  # noqa: ANN001
        accounting=None,  # noqa: ANN001
    ) -> None:
        self.flags = flags
        #: Meters frames and VLM calls and records model cost. ``None`` disables both.
        self.accounting = accounting
        self.stream = Streams.EVENTS
        self.group = ConsumerGroups.API_EVENTS
        super().__init__(bus)
        self.orchestrator = orchestrator
        self.realtime = realtime

    async def _enqueue_webhooks(self, org_id: str, payload: dict) -> None:  # noqa: ANN401
        """Queue ``event.created`` for the org's endpoints. Never stops the alert path."""
        if self.flags is None:
            return
        try:
            async with session_scope() as session:
                if await OrgFlagGate(self.flags).enabled(
                    session, org_id, "feature.outbound_webhooks"
                ):
                    await webhooks.enqueue(session, org_id, "event.created", payload)
        except Exception as exc:  # noqa: BLE001
            log.warning("could not queue webhooks for org %s: %s", org_id, exc)

    async def handle(self, fields: dict[str, str]) -> None:
        result = Bus.decode(InferenceResult, fields)

        async with session_scope() as session:
            if self.accounting is not None:
                try:
                    async with session.begin_nested():
                        await self.accounting.record_inference(session, result)
                except Exception as exc:  # noqa: BLE001
                    # Accounting must never stop an alert from being raised.
                    log.warning("accounting failed for trigger %s: %s", result.trigger_id, exc)

            trigger = (
                await session.execute(
                    sa.select(Trigger)
                    .where(Trigger.id == result.trigger_id)
                    .options(
                        selectinload(Trigger.zones),
                        selectinload(Trigger.source),
                        selectinload(Trigger.actions),
                    )
                )
            ).scalar_one_or_none()

            if trigger is None or not trigger.enabled:
                return

            try:
                preset = require_preset(trigger.preset_id)
            except UnknownPresetError:
                log.warning(
                    "event for trigger %s references unknown preset %r",
                    trigger.id,
                    trigger.preset_id,
                )
                return

            config = preset.parse_config(trigger.config)

            zones = [
                ZoneRef.model_validate(
                    {"id": z.id, "name": z.name, "polygon": list(z.polygon or [])}
                )
                for z in trigger.zones
            ]

            stage_results = StageResults(
                captured_at_ms=result.captured_at_ms,
                frame_width=result.frame_width,
                frame_height=result.frame_height,
                motion_score=result.motion_score,
                detections=result.detections or [],
                poses=result.poses or [],
                vlm=result.vlm,
            )

            # 1. Preset rule — the identical code the inference worker imports.
            verdict = await preset.interpret(
                PresetContext(
                    trigger_id=trigger.id,
                    config=config,
                    results=stage_results,
                    state=RedisPresetState(self.bus.client),
                    zones=zones,
                    context_prompt=trigger.context_prompt,
                )
            )

            # A preset can ask for a faster sample rate even on a non-match — loitering does
            # this while a dwell timer is still counting up.
            if verdict.request_burst:
                await self.bus.client.set(RedisKeys.burst_mode(result.source_id), "1", ex=20)

            if not verdict.matched:
                return

            # 2. Confidence bar, shifted by the camera's learned or overridden offset when
            # feature.feedback_thresholds is on for the org.
            threshold = trigger.confidence_threshold
            if self.flags is not None and await OrgFlagGate(self.flags).enabled(
                session, result.org_id, feedback_learning.THRESHOLD_FLAG
            ):
                threshold = feedback_learning.effective_threshold(
                    threshold,
                    await feedback_learning.current_adjustment(
                        session, result.org_id, trigger.source_id
                    ),
                )
            if verdict.confidence < threshold:
                log.debug(
                    "trigger %s matched at %.2f but threshold is %.2f",
                    trigger.id,
                    verdict.confidence,
                    threshold,
                )
                return

            captured_at = datetime.fromtimestamp(result.captured_at_ms / 1000, tz=UTC)

            # 3. Schedule. Ingest already filters, but a schedule edited mid-flight or clock skew
            # between workers would otherwise leak an out-of-hours alert.
            schedule = Schedule.model_validate(trigger.schedule) if trigger.schedule else None
            if not is_within_schedule(schedule, captured_at, trigger.source.timezone):
                log.debug("trigger %s matched outside its active window", trigger.id)
                return

            # 3b. Rules attached to the trigger (feature.rules_engine). Corroboration can raise the
            # confidence, a rule that does not hold drops the event like an inactive schedule.
            confidence = verdict.confidence
            if self.flags is not None:
                gate = await rules_engine.gate_event(
                    session,
                    self.flags,
                    org_id=result.org_id,
                    trigger_id=trigger.id,
                    preset_id=trigger.preset_id,
                    camera_name=trigger.source.name,
                    zone_names=[z.name for z in trigger.zones],
                    detections=[(d.label, d.confidence) for d in (result.detections or [])],
                    tz=trigger.source.timezone,
                    now=captured_at,
                )
                if not gate.allowed:
                    log.debug("trigger %s dropped by its rules", trigger.id)
                    return
                confidence = min(1.0, confidence + gate.boost)

            # 4. Dedup.
            dedup_key = build_dedup_key(trigger.id, result.captured_at_ms)
            existing = (
                await session.execute(
                    sa.select(Event.id).where(
                        Event.trigger_id == trigger.id, Event.dedup_key == dedup_key
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                return

            # 5. Cooldown — SET NX EX is atomic, so exactly one consumer wins the claim even
            # when a burst arrives in parallel.
            claimed = True
            if trigger.cooldown_seconds > 0:
                claimed = bool(
                    await self.bus.client.set(
                        RedisKeys.trigger_cooldown(trigger.id),
                        str(int(datetime.now(UTC).timestamp())),
                        ex=trigger.cooldown_seconds,
                        nx=True,
                    )
                )

            binding_ids = result.binding_ids
            binding_id = None
            if binding_ids is not None:
                binding_id = (
                    binding_ids.vision_language
                    or binding_ids.pose_estimation
                    or binding_ids.object_detection
                )

            # 6. Persist. Suppressed events are still recorded — a user needs to see that
            # something happened and was intentionally not alerted on, otherwise cooldown looks
            # like a missed detection.
            event = Event(
                org_id=result.org_id,
                source_id=result.source_id,
                trigger_id=trigger.id,
                status=EventStatus.CONFIRMED if claimed else EventStatus.SUPPRESSED,
                stage=result.deepest_stage,
                confidence=confidence,
                summary=verdict.summary[:500],
                captured_at=captured_at,
                dedup_key=dedup_key,
                model_binding_id=binding_id,
                detections={
                    "detections": [d.model_dump(mode="json") for d in (result.detections or [])],
                    "poses": [p.model_dump(mode="json") for p in (result.poses or [])],
                    "vlm": result.vlm.model_dump(mode="json") if result.vlm else None,
                    "evidence": verdict.evidence,
                    "latencyMs": result.latency_ms,
                    "errors": result.errors or [],
                },
            )
            session.add(event)

            try:
                await session.flush()
            except sa.exc.IntegrityError:
                # Another consumer won the dedup race. Benign — the event exists, which is the
                # outcome we wanted.
                await session.rollback()
                log.debug("event insert lost dedup race for trigger %s", trigger.id)
                return

            # Camera override first (feature.retention_settings), then the organisation value.
            retention_days = await compliance.media_days_for(
                session, result.org_id, result.source_id
            )
            expires_at = datetime.now(UTC) + timedelta(days=retention_days)

            session.add(
                EventMedia(
                    event_id=event.id,
                    kind=MediaKind.FRAME,
                    status=MediaStatus.READY,
                    storage_key=result.frame_key,
                    mime_type="image/jpeg",
                    width=result.frame_width,
                    height=result.frame_height,
                    expires_at=expires_at,
                )
            )

            wants_clip = any(a.include_clip and a.enabled for a in trigger.actions)
            clip_key = None
            if wants_clip:
                clip_key = StorageKeys.clip(result.org_id, result.source_id, event.id)
                session.add(
                    EventMedia(
                        event_id=event.id,
                        kind=MediaKind.CLIP,
                        status=MediaStatus.PENDING,
                        storage_key=clip_key,
                        mime_type="video/mp4",
                        expires_at=expires_at,
                    )
                )

            await session.flush()

            event_id = event.id
            event_status = event.status
            summary = event.summary
            confidence = event.confidence
            source_name = trigger.source.name
            trigger_name = trigger.name
            preset_id = trigger.preset_id

        # --- outside the transaction ---

        if self.realtime is not None:
            await self.realtime.emit_event(
                result.org_id,
                {
                    "id": event_id,
                    "status": event_status.value,
                    "summary": summary,
                    "confidence": confidence,
                    "capturedAt": captured_at.isoformat(),
                    "sourceId": result.source_id,
                    "sourceName": source_name,
                    "triggerId": trigger.id,
                    "triggerName": trigger_name,
                    "presetId": preset_id,
                },
            )

        if not claimed:
            log.info("event %s suppressed by cooldown", event_id)
            return

        await self._enqueue_webhooks(
            result.org_id,
            {
                "eventId": event_id,
                "sourceId": result.source_id,
                "triggerId": trigger.id,
                "status": event_status.value,
                "summary": summary,
                "confidence": confidence,
                "capturedAt": captured_at.isoformat(),
            },
        )

        # Ask ingest for the clip before dispatching. Notifications that want video read the
        # media row when they run, and the retry path re-reads it, so a clip that finishes
        # muxing a second later still reaches the recipient.
        if clip_key is not None:
            settings = get_settings()
            await self.bus.publish(
                Streams.CLIP_REQUESTS,
                ClipRequest(
                    event_id=event_id,
                    org_id=result.org_id,
                    source_id=result.source_id,
                    center_ms=result.captured_at_ms,
                    pre_seconds=settings.CLIP_PRE_SECONDS,
                    post_seconds=settings.CLIP_POST_SECONDS,
                    storage_key=clip_key,
                ),
            )

        # 7. Dispatch.
        async with session_scope() as session:
            with span("event.deliver", event_id=event_id):
                await self.orchestrator.plan_deliveries(session, event_id)
        async with session_scope() as session:
            with span("event.execute_actions", event_id=event_id):
                await self.orchestrator.execute_pending(session, event_id)

        log.info(
            'event %s confirmed: "%s" (%.0f%%, %s)',
            event_id,
            summary,
            confidence * 100,
            result.deepest_stage.value,
        )


class ClipConsumer(_Loop):
    """Marks clips READY once ingest has muxed and uploaded them.

    Clips arrive after the event, because the 5 seconds *following* the detection must elapse
    first. Notifications therefore fire before the clip exists, and this consumer retries any
    delivery that was waiting on video.
    """

    name = "api-clips"

    def __init__(self, bus: Bus, orchestrator, realtime=None) -> None:  # noqa: ANN001
        self.stream = Streams.CLIPS_READY
        self.group = ConsumerGroups.API_CLIPS
        super().__init__(bus)
        self.orchestrator = orchestrator
        self.realtime = realtime

    async def handle(self, fields: dict[str, str]) -> None:
        payload = Bus.decode(ClipReady, fields)

        async with session_scope() as session:
            media = (
                await session.execute(
                    sa.select(EventMedia)
                    .where(
                        EventMedia.event_id == payload.event_id,
                        EventMedia.kind == MediaKind.CLIP,
                    )
                    .order_by(EventMedia.created_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()

            if media is None:
                log.warning(
                    "clip ready for event %s but no CLIP media row exists",
                    payload.event_id,
                )
                return

            if not payload.ok:
                media.status = MediaStatus.FAILED
                media.fail_reason = (payload.error or "Clip extraction failed")[:300]
                # Deliberately not retried: the ring buffer has moved on, so the frames are
                # gone. Alerts still carry the snapshot.
                log.warning("clip failed for event %s: %s", payload.event_id, payload.error)
                return

            media.status = MediaStatus.READY
            media.storage_key = payload.storage_key or media.storage_key
            media.duration_ms = payload.duration_ms
            media.size_bytes = payload.size_bytes
            media.width = payload.width
            media.height = payload.height
            media.fail_reason = None

            org_id = (
                await session.execute(sa.select(Event.org_id).where(Event.id == payload.event_id))
            ).scalar_one_or_none()

        if org_id and self.realtime is not None:
            await self.realtime.emit_clip_ready(org_id, payload.event_id)

        # Any delivery still pending can now include the clip.
        async with session_scope() as session:
            await self.orchestrator.execute_pending(session, payload.event_id)


class SourceControlConsumer(_Loop):
    """Refreshes the cached bundle when configuration changes.

    Consumes the same control stream the ingest workers read, rather than having the HTTP routers
    call TriggerCache directly. That keeps the refresh path identical whether the change came
    from this replica or another one.
    """

    name = "api-control"

    def __init__(self, bus: Bus, cache) -> None:  # noqa: ANN001
        self.stream = Streams.SOURCE_CONTROL
        self.group = ConsumerGroups.API_CONTROL
        super().__init__(bus)
        self.cache = cache

    async def handle(self, fields: dict[str, str]) -> None:
        control = Bus.decode(SourceControl, fields)
        if control.action == "REMOVE":
            await self.cache.remove_source(control.source_id)
        else:
            await self.cache.publish_source(control.source_id)


class CameraHealthConsumer(_Loop):
    """Records camera liveness and tamper findings sent by ingest.

    One report per camera per ~30 seconds. The stream is trimmed so unread history cannot grow
    without bound if this consumer is down for a while.
    """

    name = "api-camera-health"
    MAX_STREAM_LENGTH = 50_000
    TRIM_EVERY = 500

    def __init__(self, bus: Bus, health) -> None:  # noqa: ANN001
        self.stream = Streams.CAMERA_HEALTH
        self.group = ConsumerGroups.API_HEALTH
        super().__init__(bus)
        self.health = health
        self._handled = 0

    async def handle(self, fields: dict[str, str]) -> None:
        report = Bus.decode(CameraHealthReport, fields)
        async with session_scope() as session:
            await self.health.handle_report(session, report)
        self._handled += 1
        if self._handled % self.TRIM_EVERY == 0:
            await self.bus.client.xtrim(
                self.stream, maxlen=self.MAX_STREAM_LENGTH, approximate=True
            )
