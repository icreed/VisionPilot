"""Camera connection test: grab one frame and report codec, resolution, latency, snapshot.

The server connects to a user-supplied address, so the SSRF guard runs first
(:func:`resolve_public_url`): only public hosts, no credentials in the URL itself. Credentials
travel separately, are used for the grab and are never logged, returned or stored by the test.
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
import re
import time
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit

import httpx
from visionpilot_core.enums import SourceKind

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


MAX_REDIRECTS = 3
MAX_PLAYLIST_BYTES = 256_000
MAX_PLAYLIST_FETCHES = 5
_URI_ATTR = re.compile(r'URI="([^"]+)"')


async def _vetted_get(
    client: httpx.AsyncClient, url: str, auth: tuple[str, str] | None, *, read_body: bool
) -> tuple[str, bytes]:
    """GET ``url`` following redirects by hand, vetting every hop with the SSRF guard.

    Returns the final URL and, when ``read_body``, up to MAX_PLAYLIST_BYTES of body. Streams are
    never read to the end, so an endless MJPEG feed is harmless.
    """
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        await resolve_public_url(current, schemes=_HTTP)
        # Credentials go only to the host the operator typed, never to a redirect target.
        same_host = urlsplit(current).netloc == urlsplit(url).netloc
        async with client.stream(
            "GET", current, auth=auth if same_host else None, follow_redirects=False
        ) as resp:
            if resp.status_code in (301, 302, 303, 307, 308):
                location = resp.headers.get("location")
                if not location:
                    raise GrabError("The camera did not answer correctly.")
                current = urljoin(current, location)
                continue
            if resp.status_code >= 400:
                raise GrabError("The camera refused the request.")
            body = b""
            if read_body:
                async for chunk in resp.aiter_bytes():
                    body += chunk
                    if len(body) >= MAX_PLAYLIST_BYTES:
                        break
            return current, body
    raise GrabError("The camera redirected too many times.")


async def vet_http_source(kind: SourceKind, url: str, *, timeout_s: float) -> str:
    """Pre-flight an HTTP camera so ffmpeg is not left to follow redirects or playlist entries.

    ffmpeg re-resolves names and follows redirects and HLS segment, key and variant URLs on any
    host. Here every redirect hop and every playlist entry (two playlist levels deep) must pass
    the SSRF guard. Returns the final URL to hand to ffmpeg. DNS rebinding between this check and
    ffmpeg's own lookup remains possible (SECURITY.md).
    """
    clean, user, password = split_credentials(url)
    auth = (user, password or "") if user else None
    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            final, body = await _vetted_get(client, clean, auth, read_body=kind == SourceKind.HLS)
            if kind == SourceKind.HLS:
                pending = [(final, body, 0)]
                fetches = 0
                while pending:
                    base, text_bytes, depth = pending.pop()
                    text = text_bytes.decode("utf-8", "replace")
                    if not text.lstrip().startswith("#EXTM3U"):
                        continue
                    for raw in text.splitlines():
                        line = raw.strip()
                        if not line:
                            continue
                        refs = _URI_ATTR.findall(line) if line.startswith("#") else [line]
                        for ref in refs:
                            target = urljoin(base, ref)
                            await resolve_public_url(target, schemes=_HTTP)
                            is_playlist = urlsplit(target).path.lower().endswith(".m3u8")
                            if is_playlist and depth < 1 and fetches < MAX_PLAYLIST_FETCHES:
                                fetches += 1
                                child, child_body = await _vetted_get(
                                    client, target, auth, read_body=True
                                )
                                pending.append((child, child_body, depth + 1))
    except httpx.HTTPError:
        raise GrabError("The camera address could not be reached.") from None
    return with_credentials(final, user, password)


class FfmpegGrabber:
    def __init__(self, ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe") -> None:
        self.ffmpeg = ffmpeg
        self.ffprobe = ffprobe

    async def _run(self, args: list[str], timeout_s: float) -> tuple[int, bytes, str]:
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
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
        if kind in (SourceKind.HTTP_MJPEG, SourceKind.HLS):
            url = await vet_http_source(kind, url, timeout_s=timeout_s)
        timeout_us = str(int(timeout_s * 1_000_000))
        common = ["-protocol_whitelist", _whitelist(kind, url)]
        if kind in (SourceKind.HTTP_MJPEG, SourceKind.HLS):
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
