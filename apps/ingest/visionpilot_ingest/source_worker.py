"""One long-lived task per camera.

A single ffmpeg process per camera produces **two** outputs:

  1. ``-c copy -f segment`` — the ring buffer. No re-encode, so it costs almost nothing
     and still gives us retroactive clips.
  2. ``fps=N ... image2pipe mjpeg`` — sampled JPEG frames on stdout for analysis.

One process rather than two matters at scale: a second process would open a second RTSP
session per camera, doubling connection count and bandwidth against the customer's
network, and many cameras cap concurrent sessions at two or three.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import UTC, datetime

import cv2
import numpy as np
from visionpilot_core import (
    Bus,
    CameraHealthReport,
    CandidateFrame,
    RedisKeys,
    StorageKeys,
    Streams,
    TamperFinding,
    TriggerBundle,
    is_within_schedule,
)
from visionpilot_core.egress_proxy import EgressProxy
from visionpilot_core.telemetry import span

from .config import settings
from .inputs import HTTP_KINDS, input_args
from .motion import MotionGate
from .privacy import apply_masks, mask_jpeg
from .ring_buffer import RingBuffer
from .storage import Storage
from .tamper import TamperMonitor

log = logging.getLogger(__name__)

# JPEG frame boundaries in the MJPEG stream.
JPEG_SOI = b"\xff\xd8"
JPEG_EOI = b"\xff\xd9"

# Cap the reassembly buffer. Without this, a desynchronised stream would grow it
# without bound and eventually exhaust memory across the whole fleet.
MAX_BUFFER_BYTES = 12 * 1024 * 1024


_egress_proxy: EgressProxy | None = None
_egress_lock = asyncio.Lock()


async def shared_egress_proxy() -> EgressProxy:
    """One loopback proxy per ingest process, started on first use by an HTTP source."""
    global _egress_proxy  # noqa: PLW0603
    async with _egress_lock:
        if _egress_proxy is None:
            proxy = EgressProxy()
            await proxy.start()
            _egress_proxy = proxy
        return _egress_proxy


class SourceWorker:
    """Owns the ffmpeg process, motion gate, and ring buffer for one camera."""

    def __init__(self, source_id: str, bus: Bus, storage: Storage) -> None:
        self.source_id = source_id
        self.bus = bus
        self.storage = storage

        self.bundle: TriggerBundle | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._stop = asyncio.Event()
        self._failures = 0

        self.ring = RingBuffer(
            settings.RING_BUFFER_DIR,
            source_id,
            settings.RING_BUFFER_SECONDS,
            settings.SEGMENT_SECONDS,
        )
        self.motion = MotionGate(
            threshold=settings.MOTION_THRESHOLD,
            pixel_delta=settings.MOTION_PIXEL_DELTA,
            analysis_width=settings.MOTION_ANALYSIS_WIDTH,
        )
        self.tamper = TamperMonitor(
            interval=settings.TAMPER_SAMPLE_SECONDS,
            confirm_seconds=settings.TAMPER_CONFIRM_SECONDS,
        )
        self._last_frame_ms = 0
        self._last_report = 0.0

    # ---------------- lifecycle ----------------

    async def run(self) -> None:
        """Supervise the capture loop, reconnecting with capped exponential backoff."""
        self.ring.prepare()
        try:
            while not self._stop.is_set():
                await self.reload_bundle()
                if self.bundle is None:
                    # Config not published yet, or source removed. Wait and re-check
                    # rather than spinning.
                    await self._sleep_or_stop(5)
                    continue

                try:
                    await self._capture_once()
                    # A clean exit means the stream ended; treat it as a fault so the
                    # camera is retried rather than silently abandoned.
                    self._failures += 1
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    self._failures += 1
                    log.warning(
                        "source %s capture failed (attempt %d): %s",
                        self.source_id,
                        self._failures,
                        exc,
                    )

                if self._stop.is_set():
                    break

                delay = min(
                    settings.RECONNECT_MAX_SECONDS,
                    settings.RECONNECT_BASE_SECONDS * (2 ** min(self._failures - 1, 6)),
                )
                log.info("source %s reconnecting in %.1fs", self.source_id, delay)
                # The previous view is gone; a stale background would fire a burst of
                # false candidates on the first frames back.
                self.motion.reset()
                self.tamper.reset()
                await self._sleep_or_stop(delay)
        finally:
            await self._terminate_process()
            self.ring.cleanup()

    async def stop(self) -> None:
        self._stop.set()
        await self._terminate_process()

    async def _sleep_or_stop(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except TimeoutError:
            pass

    async def _terminate_process(self) -> None:
        process = self._process
        self._process = None
        if process is None or process.returncode is not None:
            return
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=5)
        except TimeoutError:
            process.kill()
            await process.wait()

    # ---------------- config ----------------

    async def reload_bundle(self) -> None:
        raw = await self.bus.client.get(RedisKeys.trigger_bundle(self.source_id))
        if raw is None:
            self.bundle = None
            return
        try:
            self.bundle = TriggerBundle.model_validate_json(raw)
        except Exception as exc:  # noqa: BLE001
            log.error("source %s has an invalid bundle: %s", self.source_id, exc)
            self.bundle = None

    # ---------------- capture ----------------

    def _ring_args(self) -> list[str]:
        return [
            "-map",
            "0:v",
            "-an",
            "-c",
            "copy",
            "-f",
            "segment",
            "-segment_time",
            str(settings.SEGMENT_SECONDS),
            "-segment_format",
            "mpegts",
            "-reset_timestamps",
            "1",
            # Align cuts to the clock so filename epochs line up with segment content.
            "-segment_atclocktime",
            "1",
            "-strftime",
            "1",
            self.ring.segment_pattern(),
        ]

    def _ffmpeg_args(
        self, bundle: TriggerBundle, sample_fps: float, egress_proxy: str | None = None
    ) -> list[str]:
        scale = f"scale={settings.ANALYSIS_WIDTH}:-2"
        return [
            settings.FFMPEG_BINARY,
            "-hide_banner",
            "-loglevel",
            "error",
            # Input options include a timeout so a dead camera cannot block the task forever.
            *input_args(
                bundle.kind,
                bundle.stream_url,
                rtsp_transport=settings.RTSP_TRANSPORT,
                egress_proxy=egress_proxy,
            ),
            # Output 1: ring buffer, stream-copied. Skipped for a masked camera: copied video
            # cannot be masked without a re-encode, so clips would show the hidden regions.
            *([] if bundle.masks else self._ring_args()),
            # Output 2: sampled JPEGs for analysis.
            "-map",
            "0:v",
            "-an",
            "-vf",
            f"fps={sample_fps},{scale}",
            "-q:v",
            str(max(2, min(31, 31 - int(settings.JPEG_QUALITY / 4)))),
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "pipe:1",
        ]

    async def _capture_once(self) -> None:
        bundle = self.bundle
        assert bundle is not None

        sample_fps = await self._effective_fps(bundle)
        proxy_url: str | None = None
        if bundle.kind in HTTP_KINDS:
            proxy = await shared_egress_proxy()
            proxy_url = proxy.url
        args = self._ffmpeg_args(bundle, sample_fps, proxy_url)

        log.info(
            "source %s starting capture at %.1f fps (%d trigger(s))",
            self.source_id,
            sample_fps,
            len(bundle.triggers),
        )

        env = None
        if proxy_url is not None:
            # Belt and braces: the option above is the contract, the environment covers
            # nested protocol handlers that read it instead.
            env = {
                **os.environ,
                "http_proxy": proxy_url,
                "https_proxy": proxy_url,
                "no_proxy": "",
            }
        process = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        self._process = process
        self._failures = 0

        housekeeping = asyncio.create_task(self._housekeeping_loop())
        try:
            await self._read_frames(process)
        finally:
            housekeeping.cancel()
            with_suppressed = asyncio.gather(housekeeping, return_exceptions=True)
            await with_suppressed

            if process.returncode not in (0, None):
                stderr = b""
                if process.stderr is not None:
                    stderr = await process.stderr.read()
                raise RuntimeError(
                    f"ffmpeg exited {process.returncode}: {stderr.decode('utf-8', 'replace')[:300]}"
                )
            await self._terminate_process()

    async def _read_frames(self, process: asyncio.subprocess.Process) -> None:
        """Reassemble JPEGs from the MJPEG pipe and evaluate each one."""
        assert process.stdout is not None
        buffer = bytearray()

        while not self._stop.is_set():
            chunk = await process.stdout.read(65536)
            if not chunk:
                return  # stream ended
            buffer.extend(chunk)

            if len(buffer) > MAX_BUFFER_BYTES:
                log.warning(
                    "source %s frame buffer overflowed; resynchronising",
                    self.source_id,
                )
                # Drop to the most recent start-of-image marker rather than clearing
                # blindly, so we resume on a frame boundary.
                marker = buffer.rfind(JPEG_SOI)
                del buffer[: marker if marker > 0 else len(buffer)]
                continue

            while True:
                start = buffer.find(JPEG_SOI)
                if start < 0:
                    break
                end = buffer.find(JPEG_EOI, start + 2)
                if end < 0:
                    # Partial frame; keep the tail and wait for the rest.
                    if start > 0:
                        del buffer[:start]
                    break

                frame_bytes = bytes(buffer[start : end + 2])
                del buffer[: end + 2]
                await self._on_frame(frame_bytes)

    async def _on_frame(self, frame_bytes: bytes) -> None:
        # Capture time is approximated by arrival time. Live RTSP latency is well under
        # a second, and the ring buffer — not this value — determines clip boundaries,
        # so the small offset does not affect what a user sees.
        captured_at_ms = int(time.time() * 1000)

        image = cv2.imdecode(np.frombuffer(frame_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            return

        # Privacy masks first: motion, tamper, upload and the VLM only ever see the masked image.
        # Any failure drops the frame rather than letting an unmasked one through.
        masks = self.bundle.masks if self.bundle is not None else []
        if masks:
            try:
                image = apply_masks(image, masks)
                frame_bytes = mask_jpeg(frame_bytes, image, masks, settings.JPEG_QUALITY)
            except Exception as exc:  # noqa: BLE001
                log.error("source %s mask failed, frame dropped: %s", self.source_id, exc)
                return

        self._last_frame_ms = captured_at_ms
        await self._report_health(image)

        passed, score = self.motion.passes(image)
        if not passed:
            return

        bundle = self.bundle
        if bundle is None:
            return

        # Schedule filtering happens here, before any upload or GPU work: an
        # out-of-hours trigger should cost nothing at all.
        now = datetime.fromtimestamp(captured_at_ms / 1000, tz=UTC)
        trigger_ids = [
            t.id
            for t in bundle.triggers
            if t.enabled and is_within_schedule(t.schedule, now, bundle.timezone)
        ]
        if not trigger_ids:
            return

        height, width = image.shape[:2]
        frame_key = StorageKeys.candidate_frame(self.source_id, captured_at_ms)

        with span("ingest.candidate", source_id=self.source_id, triggers=len(trigger_ids)):
            try:
                await self.storage.put_bytes(frame_key, frame_bytes, "image/jpeg")
            except Exception as exc:  # noqa: BLE001
                log.error("source %s frame upload failed: %s", self.source_id, exc)
                return

            await self.bus.publish(
                Streams.CANDIDATES,
                CandidateFrame(
                    source_id=self.source_id,
                    org_id=bundle.org_id,
                    captured_at_ms=captured_at_ms,
                    frame_key=frame_key,
                    frame_width=width,
                    frame_height=height,
                    motion_score=round(min(1.0, score), 4),
                    trigger_ids=trigger_ids,
                ),
            )

    # ---------------- health ----------------

    async def _report_health(self, image: np.ndarray) -> None:
        """Run the tamper detectors and send a liveness report about every 30 seconds.

        The report is also the frame heartbeat the API uses to decide a camera is offline, so
        it is sent whether or not tamper detection is enabled. A failure here must never stop
        frame processing.
        """
        findings: list[TamperFinding] = []
        try:
            if settings.TAMPER_ENABLED:
                height, width = image.shape[:2]
                scale = settings.TAMPER_ANALYSIS_WIDTH / max(width, 1)
                if scale < 1:
                    small = cv2.resize(
                        image,
                        (settings.TAMPER_ANALYSIS_WIDTH, max(1, int(height * scale))),
                        interpolation=cv2.INTER_AREA,
                    )
                else:
                    small = image
                gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
                findings = [
                    TamperFinding(kind=f.kind, reason=f.reason, metrics=f.metrics)  # type: ignore[arg-type]
                    for f in self.tamper.observe(gray)
                ]
            now = time.monotonic()
            bundle = self.bundle
            if bundle is None or now - self._last_report < settings.HEALTH_REPORT_SECONDS:
                return
            self._last_report = now
            await self.bus.publish(
                Streams.CAMERA_HEALTH,
                CameraHealthReport(
                    source_id=self.source_id,
                    org_id=bundle.org_id,
                    last_frame_at_ms=self._last_frame_ms,
                    reported_at_ms=int(time.time() * 1000),
                    tamper=findings,
                ),
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("source %s health report failed: %s", self.source_id, exc)

    # ---------------- housekeeping ----------------

    async def _effective_fps(self, bundle: TriggerBundle) -> float:
        """Burst rate while a preset has asked for tighter temporal resolution."""
        burst = await self.bus.client.get(RedisKeys.burst_mode(self.source_id))
        return bundle.burst_fps if burst else bundle.sample_fps

    async def _housekeeping_loop(self) -> None:
        """Prune the ring buffer, heartbeat, and react to config or burst changes.

        Restarting ffmpeg is the only way to change the sample rate, since ``fps`` is
        fixed when the filter graph is built. That is acceptable because burst mode is
        rare and short-lived, but it is why burst is driven by a TTL key rather than
        toggled per frame.
        """
        current_revision = self.bundle.revision if self.bundle else 0
        current_fps = await self._effective_fps(self.bundle) if self.bundle else 0.0

        while not self._stop.is_set():
            await asyncio.sleep(2)

            try:
                self.ring.prune()
                await self.bus.client.set(
                    RedisKeys.source_heartbeat(self.source_id),
                    str(int(time.time())),
                    ex=30,
                )

                await self.reload_bundle()
                if self.bundle is None:
                    await self._terminate_process()
                    return

                if self.bundle.revision != current_revision:
                    log.info(
                        "source %s config changed (rev %d -> %d); restarting capture",
                        self.source_id,
                        current_revision,
                        self.bundle.revision,
                    )
                    await self._terminate_process()
                    return

                desired_fps = await self._effective_fps(self.bundle)
                if abs(desired_fps - current_fps) > 0.01:
                    log.info(
                        "source %s sample rate %.1f -> %.1f fps; restarting capture",
                        self.source_id,
                        current_fps,
                        desired_fps,
                    )
                    await self._terminate_process()
                    return
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.warning("source %s housekeeping error: %s", self.source_id, exc)
