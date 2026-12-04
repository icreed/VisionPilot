"""Camera connection test: grab one frame and report codec, resolution, latency, snapshot.

The server connects to a user-supplied address, so the SSRF guard runs first
(:func:`resolve_public_url`): only public hosts, no credentials in the URL itself. For HTTP
kinds ffmpeg then runs through the loopback egress proxy, which repeats the check at connect
time for every redirect, playlist entry and segment. Credentials travel separately, are used for
the grab and are never logged, returned or stored by the test.
When a saved source is tested, its URL is decrypted in memory and is not echoed back.

The grab itself sits behind :class:`FrameGrabber`. :class:`FfmpegGrabber` runs ``ffprobe`` and
``ffmpeg`` as subprocesses with an argument list (no shell), a protocol whitelist and a hard
timeout. It has not been run against a real camera in this repository (docs/VERIFICATION.md).
Error text from the tools is classified into fixed messages because it can contain the URL.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import time
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import quote, unquote, urlsplit, urlunsplit

from visionpilot_core.egress_proxy import EgressProxy
from visionpilot_core.enums import SourceKind

from ..config import get_settings
from .netguard import UnsafeUrl, resolve_public_url

log = logging.getLogger(__name__)

FLAG = "feature.connection_test"
MAX_SNAPSHOT_BYTES = 300_000
DEFAULT_TIMEOUT = 15.0
MAX_CONCURRENT = 4

_RTSP = frozenset({"rtsp", "rtsps"})
_HTTP = frozenset({"http", "https"})
_slots = asyncio.Semaphore(MAX_CONCURRENT)


class GrabError(Exception):
    """The camera could not be read. The message is fixed text, safe to show."""


@dataclass(frozen=True, slots=True)
class GrabResult:
    codec: str | None
    width: int | None
    height: int | None
    jpeg: bytes


class FrameGrabber(Protocol):
    async def grab(self, url: str, kind: SourceKind, *, timeout_s: float) -> GrabResult: ...


@dataclass(frozen=True, slots=True)
class ConnectionReport:
    ok: bool
    codec: str | None = None
    width: int | None = None
    height: int | None = None
    latency_ms: int | None = None
    snapshot_base64: str | None = None
    error: str | None = None


def classify_failure(stderr: str) -> str:
    """Map tool output to a fixed message. The raw text is never returned."""
    text = stderr.lower()
    if "401" in text or "unauthorized" in text or "authorization" in text:
        return "The camera rejected the username or password."
    if "404" in text or "not found" in text:
        return "The camera has no stream at that path."
    if "refused" in text:
        return "The camera refused the connection. Check the address and port."
    if "timed out" in text or "timeout" in text:
        return "The camera did not answer in time."
    if "no route" in text or "unreachable" in text or "name or service" in text:
        return "The camera address could not be reached."
    return "Could not read a frame from the camera."


def _whitelist(kind: SourceKind, url: str) -> str:
    if kind in (SourceKind.HTTP_MJPEG, SourceKind.HLS):
        return "http,https,tcp,tls,crypto"
    return "rtsp,rtsps,tcp,tls,rtp,udp,crypto"


class FfmpegGrabber:
    def __init__(self, ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe") -> None:
        self.ffmpeg = ffmpeg
        self.ffprobe = ffprobe

    async def _run(
        self, args: list[str], timeout_s: float, env: dict[str, str] | None = None
    ) -> tuple[int, bytes, str]:
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError:
            raise GrabError("The connection test is not available on this server.") from None
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise GrabError("The camera did not answer in time.") from None
        return proc.returncode or 0, out, err.decode("utf-8", "replace")

    async def grab(self, url: str, kind: SourceKind, *, timeout_s: float) -> GrabResult:
        settings = get_settings()
        if settings.EGRESS_POLICY_ENFORCED:
            # The network only lets this container reach the shared egress proxy, which speaks
            # HTTP. A direct RTSP connection would be dropped by the policy, so refuse it up
            # front with a clear message instead of timing out.
            if kind not in (SourceKind.HTTP_MJPEG, SourceKind.HLS):
                raise GrabError(
                    "This camera type cannot be tested from the cloud. "
                    "Test it from the on-site connector."
                )
            return await self._grab(url, kind, timeout_s, settings.EGRESS_PROXY_URL)
        if kind in (SourceKind.HTTP_MJPEG, SourceKind.HLS):
            # ffmpeg fetches redirects, playlist entries and segments itself, so the check has to
            # sit on its connections. The loopback egress proxy resolves every target and only
            # connects to public addresses, the same control the ingest workers use.
            proxy = EgressProxy()
            await proxy.start()
            try:
                return await self._grab(url, kind, timeout_s, proxy.url)
            finally:
                await proxy.close()
        return await self._grab(url, kind, timeout_s, None)

    async def _grab(
        self, url: str, kind: SourceKind, timeout_s: float, proxy_url: str | None
    ) -> GrabResult:
        timeout_us = str(int(timeout_s * 1_000_000))
        common = ["-protocol_whitelist", _whitelist(kind, url)]
        env: dict[str, str] | None = None
        if proxy_url:
            common = ["-http_proxy", proxy_url, *common]
            env = {k: v for k, v in os.environ.items() if k.lower() != "no_proxy"} | {
                "http_proxy": proxy_url,
                "https_proxy": proxy_url,
            }
            transport: list[str] = ["-rw_timeout", timeout_us]
        else:
            transport = ["-rtsp_transport", "tcp", "-timeout", timeout_us]

        code, out, err = await self._run(
            [
                self.ffprobe,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=codec_name,width,height",
                "-of",
                "json",
                *common,
                *transport,
                "-i",
                url,
            ],  # fmt: skip
            timeout_s,
            env,
        )
        if code != 0:
            raise GrabError(classify_failure(err))
        try:
            stream = json.loads(out)["streams"][0]
        except (ValueError, KeyError, IndexError):
            raise GrabError("The camera did not report a video stream.") from None

        code, jpeg, err = await self._run(
            [
                self.ffmpeg,
                "-v",
                "error",
                *common,
                *transport,
                "-i",
                url,
                "-frames:v",
                "1",
                "-vf",
                "scale='min(640,iw)':-2",
                "-f",
                "image2pipe",
                "-vcodec",
                "mjpeg",
                "-q:v",
                "5",
                "-",
            ],  # fmt: skip
            timeout_s,
            env,
        )
        if code != 0 or not jpeg:
            raise GrabError(classify_failure(err))
        return GrabResult(
            codec=str(stream.get("codec_name") or "")[:16] or None,
            width=_int(stream.get("width")),
            height=_int(stream.get("height")),
            jpeg=jpeg,
        )


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and value > 0 else None


def split_credentials(url: str) -> tuple[str, str | None, str | None]:
    """``(url without userinfo, username, password)``. Raises ``ValueError`` for a bad URL."""
    parts = urlsplit(url.strip())
    parts.port  # noqa: B018 - raises ValueError when malformed
    if not parts.hostname:
        raise ValueError("missing host")
    netloc = parts.netloc.rpartition("@")[2]
    clean = urlunsplit((parts.scheme, netloc, parts.path, parts.query, ""))
    # Decoded here, encoded again by with_credentials, so a reserved character in a password
    # survives the round trip exactly once.
    return (
        clean,
        unquote(parts.username) if parts.username is not None else None,
        unquote(parts.password) if parts.password is not None else None,
    )


def with_credentials(url: str, username: str | None, password: str | None) -> str:
    if not username:
        return url
    parts = urlsplit(url)
    auth = quote(username, safe="")
    if password is not None:
        auth += ":" + quote(password, safe="")
    return urlunsplit((parts.scheme, f"{auth}@{parts.netloc}", parts.path, parts.query, ""))


async def check_target(kind: SourceKind, url: str) -> tuple[str, str | None, str | None]:
    """Validate the URL and return ``(connect_url, username, password)``.

    Raises :class:`UnsafeUrl` for a non-public host or a bad scheme, ``ValueError`` for a
    malformed URL. For plain RTSP the vetted IP replaces the host, so a DNS answer that changes
    between the check and the connection cannot redirect the grab.
    """
    schemes = _HTTP if kind in (SourceKind.HTTP_MJPEG, SourceKind.HLS) else _RTSP
    clean, user, password = split_credentials(url)
    target = await resolve_public_url(clean, schemes=schemes)
    connect = clean
    if target.scheme == "rtsp":
        parts = urlsplit(clean)
        ip = f"[{target.ip}]" if ":" in target.ip else target.ip
        port = parts.port or 554  # the guard's default is the web port, not RTSP's
        connect = urlunsplit((parts.scheme, f"{ip}:{port}", parts.path, parts.query, ""))
    return with_credentials(connect, user, password), user, password


async def run_test(
    grabber: FrameGrabber, kind: SourceKind, url: str, *, timeout_s: float = DEFAULT_TIMEOUT
) -> ConnectionReport:
    """Run one test. Raises :class:`UnsafeUrl` or ``ValueError`` for an unacceptable target."""
    connect_url, _, _ = await check_target(kind, url)
    started = time.monotonic()
    async with _slots:
        try:
            result = await grabber.grab(connect_url, kind, timeout_s=timeout_s)
        except GrabError as exc:
            return ConnectionReport(ok=False, error=str(exc))
        except UnsafeUrl:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("connection test failed: %s", type(exc).__name__)
            return ConnectionReport(ok=False, error="Could not read a frame from the camera.")
    latency = int((time.monotonic() - started) * 1000)
    if not result.jpeg or len(result.jpeg) > MAX_SNAPSHOT_BYTES:
        return ConnectionReport(ok=False, error="The camera returned an unusable frame.")
    return ConnectionReport(
        ok=True,
        codec=result.codec,
        width=result.width,
        height=result.height,
        latency_ms=latency,
        snapshot_base64=base64.b64encode(result.jpeg).decode(),
    )


__all__ = [
    "FLAG",
    "FfmpegGrabber",
    "FrameGrabber",
    "GrabError",
    "GrabResult",
    "ConnectionReport",
    "UnsafeUrl",
    "run_test",
]
