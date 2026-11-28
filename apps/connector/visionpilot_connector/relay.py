"""RTSP relay: pull a LAN camera, mask, select, and hand frames or clips to an uploader.

The cloud never connects to the camera. Frames come from ffmpeg (``FfmpegRunner``), pass the
mask hook, and only selected frames leave the site. The mask runs before selection output is
handed over, and a failing mask drops the frame: an unmasked frame is never uploaded when a
mask is configured.

Selection is a minimum interval per camera plus, optionally, edge inference (``edge.py``):
``select_factory`` builds one selector per camera. ``select`` is the older bool hook.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Protocol

from visionpilot_core.connector import AssignedSource

from .edge import Decision

log = logging.getLogger(__name__)

#: ``(jpeg bytes, source id) -> jpeg bytes``. Blurs or blacks out private zones.
MaskHook = Callable[[bytes, str], bytes]
#: ``(jpeg bytes, seconds since last upload) -> keep``. Replace with a detector later.
SelectHook = Callable[[bytes, float], bool]


class FfmpegRunner(Protocol):
    def frames(self, url: str, fps: float) -> AsyncIterator[bytes]:
        """Yield JPEG frames from ``url`` until the stream ends."""
        ...


class FrameSelector(Protocol):
    """Per camera selector with a motion score (``edge.EdgeSelector``)."""

    def decide(self, jpeg: bytes) -> Decision: ...


class Uploader(Protocol):
    async def upload_frame(
        self, source_id: str, jpeg: bytes, captured_at: float, motion: float = 0.0
    ) -> None: ...

    async def upload_clip(
        self, source_id: str, frames: list[bytes], captured_at: float
    ) -> None: ...


def ffmpeg_args(ffmpeg: str, url: str, fps: float) -> list[str]:
    """MJPEG-over-pipe command for an RTSP URL on the LAN."""
    return [
        ffmpeg,
        "-nostdin",
        "-loglevel",
        "error",
        "-rtsp_transport",
        "tcp",
        "-stimeout",
        "10000000",
        "-i",
        url,
        "-vf",
        f"fps={fps}",
        "-f",
        "image2pipe",
        "-vcodec",
        "mjpeg",
        "-",
    ]


class SubprocessFfmpegRunner:
    """Real runner. Not exercised by the tests (no ffmpeg in CI); see docs/HARDWARE.md."""

    def __init__(self, ffmpeg: str = "ffmpeg") -> None:
        self._ffmpeg = ffmpeg

    async def frames(self, url: str, fps: float) -> AsyncIterator[bytes]:
        proc = await asyncio.create_subprocess_exec(
            *ffmpeg_args(self._ffmpeg, url, fps),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        assert proc.stdout is not None
        buffer = b""
        try:
            while chunk := await proc.stdout.read(65536):
                buffer += chunk
                while True:
                    end = buffer.find(b"\xff\xd9")  # JPEG end of image
                    if end < 0:
                        break
                    frame, buffer = buffer[: end + 2], buffer[end + 2 :]
                    yield frame
        finally:
            if proc.returncode is None:
                proc.kill()
            await proc.wait()


@dataclass(slots=True)
class RelayStats:
    seen: int = 0
    uploaded: int = 0
    clips: int = 0
    masked_failures: int = 0


class RtspRelay:
    def __init__(
        self,
        runner: FfmpegRunner,
        uploader: Uploader,
        *,
        min_interval_s: float = 2.0,
        clip_frames: int = 0,
        mask: MaskHook | None = None,
        select: SelectHook | None = None,
        select_factory: Callable[[str], FrameSelector] | None = None,
    ) -> None:
        self._runner = runner
        self._uploader = uploader
        self._min_interval = min_interval_s
        self._clip_frames = clip_frames
        self._mask = mask
        self._select = select
        self._select_factory = select_factory

    async def run_source(self, source: AssignedSource, *, clock: Callable[[], float]) -> RelayStats:
        """Relay one camera until its stream ends. ``clock`` is injected for tests."""
        stats = RelayStats()
        recent: deque[bytes] = deque(maxlen=max(self._clip_frames, 1))
        last_upload: float | None = None
        selector = self._select_factory(source.source_id) if self._select_factory else None
        async for raw in self._runner.frames(source.url, source.sample_fps):
            stats.seen += 1
            frame = raw
            if self._mask is not None:
                try:
                    frame = self._mask(raw, source.source_id)
                except Exception:  # noqa: BLE001 - fail closed: never upload an unmasked frame
                    stats.masked_failures += 1
                    log.warning("mask failed for %s; frame dropped", source.source_id)
                    continue
            recent.append(frame)
            now = clock()
            since = float("inf") if last_upload is None else now - last_upload
            if since < self._min_interval:
                continue
            motion = 0.0
            if selector is not None:
                decision = selector.decide(frame)
                if not decision.keep:
                    continue
                motion = decision.motion
            if self._select is not None and not self._select(frame, since):
                continue
            last_upload = now
            if self._clip_frames > 0:
                await self._uploader.upload_clip(source.source_id, list(recent), now)
                stats.clips += 1
            else:
                await self._uploader.upload_frame(source.source_id, frame, now, motion)
            stats.uploaded += 1
        return stats
