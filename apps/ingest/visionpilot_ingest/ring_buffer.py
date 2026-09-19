"""Rolling on-disk buffer of recorded segments, and clip extraction from it.

Why this exists: by the time a detection fires, the interesting moment has already
happened. Without a buffer, an alert clip shows the aftermath — someone already inside
the fence — instead of the approach. So ffmpeg continuously writes short segments with
``-c copy`` (no re-encode, therefore nearly free), and a clip is cut retroactively from
[T-pre, T+post].

Segments are named ``seg_<epoch_seconds>.ts`` via ffmpeg's ``strftime``, which makes the
wall-clock mapping a filename parse rather than bookkeeping that can drift from reality.
MPEG-TS specifically because it concatenates cleanly and survives a truncated final
segment when a process is killed mid-write — MP4 would leave an unreadable file.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

SEGMENT_PREFIX = "seg_"
SEGMENT_SUFFIX = ".ts"


@dataclass(frozen=True)
class Segment:
    path: Path
    start_ms: int
    duration_ms: int

    @property
    def end_ms(self) -> int:
        return self.start_ms + self.duration_ms


class RingBuffer:
    """Per-source segment directory with age-based pruning."""

    def __init__(
        self,
        base_dir: str,
        source_id: str,
        retention_seconds: int,
        segment_seconds: int,
    ) -> None:
        self.dir = Path(base_dir) / source_id
        self.retention_seconds = retention_seconds
        self.segment_seconds = segment_seconds

    def prepare(self) -> None:
        """Create the directory, discarding anything left by a previous run.

        Stale segments from a prior process would otherwise be treated as current
        footage and could be spliced into a clip for a completely different moment.
        """
        if self.dir.exists():
            shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True, exist_ok=True)

    def segment_pattern(self) -> str:
        return str(self.dir / f"{SEGMENT_PREFIX}%s{SEGMENT_SUFFIX}")

    def list_segments(self) -> list[Segment]:
        segments: list[Segment] = []
        if not self.dir.exists():
            return segments

        for entry in sorted(self.dir.glob(f"{SEGMENT_PREFIX}*{SEGMENT_SUFFIX}")):
            stem = entry.stem[len(SEGMENT_PREFIX) :]
            try:
                start_s = int(stem)
            except ValueError:
                continue
            segments.append(
                Segment(
                    path=entry,
                    start_ms=start_s * 1000,
                    duration_ms=self.segment_seconds * 1000,
                )
            )
        return segments

    def prune(self) -> int:
        """Delete segments older than the retention window. Returns count removed."""
        cutoff_ms = int(time.time() * 1000) - (self.retention_seconds * 1000)
        removed = 0
        for segment in self.list_segments():
            # Compare against end_ms so the segment covering the cutoff survives.
            if segment.end_ms < cutoff_ms:
                try:
                    segment.path.unlink(missing_ok=True)
                    removed += 1
                except OSError as exc:
                    log.warning("could not prune %s: %s", segment.path, exc)
        return removed

    def cleanup(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)

    def segments_covering(self, start_ms: int, end_ms: int) -> list[Segment]:
        """Segments overlapping [start_ms, end_ms], in order."""
        return [s for s in self.list_segments() if s.end_ms > start_ms and s.start_ms < end_ms]


@dataclass
class ClipResult:
    ok: bool
    path: Path | None = None
    duration_ms: int | None = None
    bytes: int | None = None
    width: int | None = None
    height: int | None = None
    error: str | None = None


async def extract_clip(
    ring: RingBuffer,
    center_ms: int,
    pre_seconds: float,
    post_seconds: float,
    output_path: Path,
    ffmpeg: str = "ffmpeg",
) -> ClipResult:
    """Cut [center-pre, center+post] out of the ring buffer.

    The post-roll has to exist before we can cut it, so the caller waits for it to
    elapse. Segments are concatenated and then re-encoded rather than stream-copied:
    ``-c copy`` can only cut on keyframes, which would slew the clip boundaries by up to
    a GOP and could drop the detection moment itself. Re-encoding ten seconds of video
    is cheap next to being off by two seconds on an alert clip.
    """
    start_ms = center_ms - int(pre_seconds * 1000)
    end_ms = center_ms + int(post_seconds * 1000)

    segments = ring.segments_covering(start_ms, end_ms)
    if not segments:
        return ClipResult(
            ok=False,
            error="No buffered footage covers the requested window (buffer may have rolled over)",
        )

    # Offset from the start of the first segment, since the concatenated timeline
    # begins there rather than at the requested instant.
    offset_ms = max(0, start_ms - segments[0].start_ms)
    duration_ms = end_ms - start_ms

    concat_file = output_path.with_suffix(".concat.txt")
    try:
        concat_file.write_text(
            "".join(f"file '{s.path.as_posix()}'\n" for s in segments),
            encoding="utf-8",
        )

        args = [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_file),
            "-ss",
            f"{offset_ms / 1000:.3f}",
            "-t",
            f"{duration_ms / 1000:.3f}",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "26",
            "-pix_fmt",
            "yuv420p",
            # faststart so the clip streams in a browser without a full download.
            "-movflags",
            "+faststart",
            "-an",
            str(output_path),
        ]

        process = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=90)
        except TimeoutError:
            process.kill()
            await process.wait()
            return ClipResult(ok=False, error="Clip extraction timed out")

        if process.returncode != 0:
            return ClipResult(
                ok=False,
                error=f"ffmpeg exited {process.returncode}: "
                f"{stderr.decode('utf-8', 'replace')[:300]}",
            )

        # stat() runs off-thread: the clips directory is a mounted volume in production, where
        # a single stat can block for milliseconds. This coroutine shares an event loop with
        # the frame pump for every camera on this replica, so it must not stall it.
        #
        # One stat instead of exists()-then-stat(): the pair is two syscalls with a race in
        # between, and a missing file already surfaces as OSError here.
        try:
            size = (await asyncio.to_thread(output_path.stat)).st_size
        except OSError:
            return ClipResult(ok=False, error="ffmpeg produced no clip file")

        if size == 0:
            return ClipResult(ok=False, error="ffmpeg produced an empty clip")

        return ClipResult(
            ok=True,
            path=output_path,
            duration_ms=duration_ms,
            bytes=size,
        )
    except Exception as exc:  # noqa: BLE001 - reported back over the bus
        return ClipResult(ok=False, error=f"{type(exc).__name__}: {exc}")
    finally:
        # Cleanup must never mask the real result above.
        with suppress(OSError):
            concat_file.unlink(missing_ok=True)
