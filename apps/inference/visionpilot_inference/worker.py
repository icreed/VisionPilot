"""Consumes candidate frames, runs the cascade, publishes raw results.

Batching strategy, which is where the GPU economics live:

  1. Read up to ``INFERENCE_BATCH_SIZE`` candidates from ``vp:candidates``.
  2. Fetch every frame concurrently.
  3. Run Stage 1 **once per frame** using the union of all its triggers' class/confidence
     needs, then let each trigger filter that superset down.
  4. Run Stage 2 once per frame, only for frames whose triggers actually need pose.
  5. Run Stage 3 per trigger, only where the plan's gates allow — this is the only stage
     that cannot be shared, because each trigger has a different question.

Steps 3 and 4 are what stop cost scaling with the number of *rules*. A camera with six
triggers costs one detection pass, not six.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid

import cv2
import numpy as np
from visionpilot_core import (
    BindingIds,
    Bus,
    CandidateFrame,
    Capability,
    ConsumerGroups,
    InferenceResult,
    ModelUsage,
    RedisKeys,
    Streams,
    TriggerBundle,
    TriggerBundleEntry,
)
from visionpilot_core.telemetry import extract_trace_context, span

from .cascade import (
    Cascade,
    call_cost_micros,
    needs_pose,
    union_stage1_request,
    union_stage2_request,
)
from .config import settings
from .providers import ProviderError
from .router import ModelRouter
from .storage import Storage

log = logging.getLogger(__name__)

QUOTA_CACHE_SECONDS = 10.0


class _Job:
    """One candidate frame, decoded, with the triggers that want it."""

    __slots__ = ("candidate", "frame", "jpeg", "triggers", "bundle")

    def __init__(
        self,
        candidate: CandidateFrame,
        frame: np.ndarray,
        jpeg: bytes,
        triggers: list[TriggerBundleEntry],
        bundle: TriggerBundle,
    ) -> None:
        self.candidate = candidate
        self.frame = frame
        self.jpeg = jpeg
        self.triggers = triggers
        self.bundle = bundle


class InferenceWorker:
    def __init__(self) -> None:
        self.bus = Bus(settings.REDIS_URL)
        self.storage = Storage(
            endpoint=settings.S3_ENDPOINT,
            region=settings.S3_REGION,
            bucket=settings.S3_BUCKET,
            access_key=settings.S3_ACCESS_KEY_ID,
            secret_key=settings.S3_SECRET_ACCESS_KEY,
        )
        self.router = ModelRouter(self.bus)
        self.cascade = Cascade(self.router)
        self.consumer = f"inference-{uuid.uuid4().hex[:8]}"
        self._stop = asyncio.Event()
        self._bundles: dict[str, TriggerBundle] = {}
        #: org id -> (checked at, blocked), see ``_vlm_blocked``.
        self._quota_cache: dict[str, tuple[float, bool]] = {}

    # ---------------- lifecycle ----------------

    async def run(self) -> None:
        await self.bus.ensure_group(Streams.CANDIDATES, ConsumerGroups.INFERENCE)
        await self.router.refresh()
        log.info("inference worker started as %s", self.consumer)

        routing_task = asyncio.create_task(self._routing_refresh_loop())
        try:
            while not self._stop.is_set():
                try:
                    await self._tick()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    log.error("worker tick failed: %s", exc)
                    await asyncio.sleep(2)
        finally:
            routing_task.cancel()
            await asyncio.gather(routing_task, return_exceptions=True)
            await self.bus.close()

    async def stop(self) -> None:
        self._stop.set()

    def stop_sync(self) -> None:
        """Signal-handler entrypoint. ``add_signal_handler`` needs a plain callable."""
        self._stop.set()

    async def _routing_refresh_loop(self) -> None:
        """Pick up model activations without a restart."""
        while not self._stop.is_set():
            await asyncio.sleep(10)
            try:
                await self.router.refresh()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.warning("routing refresh failed: %s", exc)

    # ---------------- main loop ----------------

    async def _tick(self) -> None:
        messages = await self.bus.read_group(
            Streams.CANDIDATES,
            ConsumerGroups.INFERENCE,
            self.consumer,
            count=settings.INFERENCE_BATCH_SIZE,
            block_ms=max(50, settings.BATCH_WINDOW_MS),
        )
        if not messages:
            return

        candidates: list[tuple[str, CandidateFrame]] = []
        for message_id, fields in messages:
            try:
                candidates.append((message_id, Bus.decode(CandidateFrame, fields)))
            except Exception as exc:  # noqa: BLE001
                # Malformed: log and ACK, or it blocks the group forever.
                log.error("dropping malformed candidate %s: %s", message_id, exc)
                await self.bus.ack(Streams.CANDIDATES, ConsumerGroups.INFERENCE, message_id)

        if not candidates:
            return

        jobs = await self._build_jobs([c for _, c in candidates])

        # The batch continues the trace of the first frame that carries one.
        parent = next(
            (ctx for ctx in (extract_trace_context(f) for _, f in messages) if ctx is not None),
            None,
        )
        try:
            await self._process_batch(jobs, parent)
        finally:
            # ACK regardless. A frame is a perishable, redundant observation — at 3fps the
            # next one is 300ms away — so retrying a failed frame is worth less than the
            # risk of wedging the consumer group on a persistent fault.
            for message_id, _ in candidates:
                await self.bus.ack(Streams.CANDIDATES, ConsumerGroups.INFERENCE, message_id)

    async def _build_jobs(self, candidates: list[CandidateFrame]) -> list[_Job]:
        """Load bundles, fetch frames concurrently, decode."""
        for candidate in candidates:
            if candidate.source_id not in self._bundles:
                await self._load_bundle(candidate.source_id)

        async def fetch(candidate: CandidateFrame) -> _Job | None:
            bundle = self._bundles.get(candidate.source_id)
            if bundle is None:
                return None

            wanted = set(candidate.trigger_ids)
            triggers = [t for t in bundle.triggers if t.id in wanted and t.enabled]
            if not triggers:
                # Config changed between publish and consume; the frame is now moot.
                return None

            try:
                jpeg = await self.storage.get_bytes(candidate.frame_key)
            except Exception as exc:  # noqa: BLE001
                log.warning("could not fetch frame %s: %s", candidate.frame_key, exc)
                return None

            frame = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
            if frame is None:
                log.warning("frame %s did not decode", candidate.frame_key)
                return None

            return _Job(candidate, frame, jpeg, triggers, bundle)

        results = await asyncio.gather(*(fetch(c) for c in candidates), return_exceptions=True)

        jobs: list[_Job] = []
        for result in results:
            if isinstance(result, _Job):
                jobs.append(result)
            elif isinstance(result, BaseException):
                log.warning("job preparation failed: %s", result)
        return jobs

    async def _load_bundle(self, source_id: str) -> None:
        raw = await self.bus.client.get(RedisKeys.trigger_bundle(source_id))
        if raw is None:
            return
        try:
            self._bundles[source_id] = TriggerBundle.model_validate_json(raw)
        except Exception as exc:  # noqa: BLE001
            log.error("invalid bundle for source %s: %s", source_id, exc)

    async def _vlm_blocked(self, org_id: str) -> bool:
        """True while the API reports ``org_id`` over a hard ``vlm_calls`` quota.

        The answer is cached for ``QUOTA_CACHE_SECONDS`` so a busy org costs one Redis read per
        interval, not one per frame. A Redis failure fails open: dropping detections because the
        quota key could not be read is worse than a few extra VLM calls.
        """
        now = time.monotonic()
        cached = self._quota_cache.get(org_id)
        if cached is not None and now - cached[0] < QUOTA_CACHE_SECONDS:
            return cached[1]
        try:
            blocked = bool(await self.bus.client.exists(RedisKeys.quota_block(org_id, "vlm_calls")))
        except Exception as exc:  # noqa: BLE001
            log.warning("quota lookup failed for %s: %s", org_id, exc)
            blocked = False
        self._quota_cache[org_id] = (now, blocked)
        return blocked

    async def _process_batch(self, jobs: list[_Job], parent: object = None) -> None:
        with span("inference.batch", parent=parent, frames=len(jobs)):
            await self._process_batch_inner(jobs)

    async def _process_batch_inner(self, jobs: list[_Job]) -> None:
        if not jobs:
            return

        # ---- shared Stage 1, one GPU call for the whole batch ----
        detections_by_job: dict[int, list] = {}
        detect_binding: str | None = None
        #: Each frame's share of the batch's per-call price, in millionths of a dollar.
        detect_share = 0
        pose_share = 0

        detect_jobs = [j for j in jobs if union_stage1_request(j.triggers) is not None]
        if detect_jobs:
            union = union_stage1_request([t for j in detect_jobs for t in j.triggers])
            assert union is not None
            try:
                # All triggers in a batch share the capability, so any preset id resolves
                # the same default binding; a preset-specific override still applies
                # because per-trigger Stage 1 falls back to its own resolve() path.
                resolved = self.router.resolve(
                    Capability.OBJECT_DETECTION, detect_jobs[0].triggers[0].preset_id
                )
                batched = await resolved.instance.detect(
                    [j.frame for j in detect_jobs],
                    union.classes,
                    union.min_confidence,
                    resolved.params,
                )
                detect_binding = resolved.binding_id
                detect_share = call_cost_micros(resolved.params) // max(1, len(detect_jobs))
                for index, job in enumerate(detect_jobs):
                    detections_by_job[id(job)] = batched[index] if index < len(batched) else []
            except ProviderError as exc:
                log.error("batched stage 1 failed: %s", exc)

        # ---- shared Stage 2, only for frames that need pose ----
        poses_by_job: dict[int, list] = {}
        pose_binding: str | None = None

        pose_jobs = [
            j
            for j in jobs
            if needs_pose(j.triggers)
            # Only worth pose if Stage 1 already found something on that frame.
            and detections_by_job.get(id(j))
        ]
        if pose_jobs:
            union2 = union_stage2_request([t for j in pose_jobs for t in j.triggers])
            assert union2 is not None
            try:
                resolved = self.router.resolve(
                    Capability.POSE_ESTIMATION, pose_jobs[0].triggers[0].preset_id
                )
                batched_poses = await resolved.instance.estimate(
                    [j.frame for j in pose_jobs], union2.min_confidence, resolved.params
                )
                pose_binding = resolved.binding_id
                pose_share = call_cost_micros(resolved.params) // max(1, len(pose_jobs))
                for index, job in enumerate(pose_jobs):
                    poses_by_job[id(job)] = (
                        batched_poses[index] if index < len(batched_poses) else []
                    )
            except ProviderError as exc:
                log.error("batched stage 2 failed: %s", exc)

        # ---- per-trigger cascade (Stage 3 is the only unshared stage) ----
        published = 0
        for job in jobs:
            # Stages 1 and 2 are shared by every trigger on the frame, so their cost is
            # attributed once, to the first trigger that publishes.
            shared_usage: list[ModelUsage] = []
            if id(job) in detections_by_job:
                shared_usage.append(
                    ModelUsage(kind="detect", binding_id=detect_binding, cost_micros=detect_share)
                )
            if id(job) in poses_by_job:
                shared_usage.append(
                    ModelUsage(kind="pose", binding_id=pose_binding, cost_micros=pose_share)
                )
            vlm_allowed = not await self._vlm_blocked(job.candidate.org_id)
            for trigger in job.triggers:
                outcome = await self.cascade.run(
                    trigger=trigger,
                    frame=job.frame,
                    frame_jpeg=job.jpeg,
                    precomputed_detections=detections_by_job.get(id(job)),
                    precomputed_detection_binding=detect_binding,
                    precomputed_poses=poses_by_job.get(id(job)),
                    precomputed_pose_binding=pose_binding,
                    vlm_allowed=vlm_allowed,
                )

                if not outcome.publish:
                    continue

                await self.bus.publish(
                    Streams.EVENTS,
                    InferenceResult(
                        org_id=job.candidate.org_id,
                        source_id=job.candidate.source_id,
                        trigger_id=trigger.id,
                        captured_at_ms=job.candidate.captured_at_ms,
                        deepest_stage=outcome.deepest_stage,  # type: ignore[arg-type]
                        frame_key=job.candidate.frame_key,
                        frame_width=job.candidate.frame_width,
                        frame_height=job.candidate.frame_height,
                        motion_score=job.candidate.motion_score,
                        detections=outcome.detections,
                        poses=outcome.poses,
                        vlm=outcome.vlm,
                        binding_ids=BindingIds(
                            object_detection=outcome.binding_ids.get("OBJECT_DETECTION"),
                            pose_estimation=outcome.binding_ids.get("POSE_ESTIMATION"),
                            vision_language=outcome.binding_ids.get("VISION_LANGUAGE"),
                        ),
                        model_usage=[*shared_usage, *outcome.usage] or None,
                        latency_ms=round(outcome.latency_ms, 2),
                        errors=outcome.errors or None,
                    ),
                )
                shared_usage = []
                published += 1

        if published:
            log.info("batch of %d frame(s) -> %d result(s) published", len(jobs), published)
