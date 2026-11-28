"""Mux a few JPEG frames into an MP4 clip with ffmpeg.

Not exercised by the tests (no ffmpeg in CI); see docs/VERIFICATION.md. Tests use a fake
``ClipMuxer``.
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from typing import Protocol


class ClipMuxError(Exception):
    """ffmpeg missing or failed. The caller falls back to uploading the newest frame."""


class ClipMuxer(Protocol):
    async def mux(self, frames: list[bytes]) -> bytes: ...


def mux_args(ffmpeg: str, fps: float, out_path: str) -> list[str]:
    return [
        ffmpeg,
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "image2pipe",
        "-framerate",
        str(fps),
        "-vcodec",
        "mjpeg",
        "-i",
        "-",
        "-vf",
        "scale=trunc(iw/2)*2:trunc(ih/2)*2",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        "-f",
        "mp4",
        out_path,
    ]


class FfmpegClipMuxer:
    def __init__(self, ffmpeg: str = "ffmpeg", fps: float = 2.0, timeout_s: float = 60.0) -> None:
        self._ffmpeg = ffmpeg
        self._fps = fps
        self._timeout = timeout_s

    async def mux(self, frames: list[bytes]) -> bytes:
        if not frames:
            raise ClipMuxError("no frames")
        with tempfile.TemporaryDirectory(prefix="vp-clip-") as tmp:
            out = Path(tmp) / "clip.mp4"
            try:
                proc = await asyncio.create_subprocess_exec(
                    *mux_args(self._ffmpeg, self._fps, str(out)),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
            except OSError as exc:
                raise ClipMuxError(f"ffmpeg not runnable: {exc.__class__.__name__}") from exc
            try:
                await asyncio.wait_for(proc.communicate(b"".join(frames)), self._timeout)
            except TimeoutError as exc:
                proc.kill()
                await proc.wait()
                raise ClipMuxError("ffmpeg timed out") from exc
            if proc.returncode != 0 or not out.exists():
                raise ClipMuxError("ffmpeg failed")
            return out.read_bytes()
