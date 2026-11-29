"""Loopback forward proxy that ffmpeg must use for user supplied MJPEG and HLS URLs.

The API checks a submitted URL once. ffmpeg then follows redirects and fetches HLS variant and
segment URLs on any host, and re-resolves names itself, so a first-hop check cannot cover it.
Routing ffmpeg through this proxy moves the check to connect time, for every hop:

* the target host is resolved here, every answer must be public (``is_blocked_ip``), and the
  connection goes to the vetted IP, so a name cannot rebind between check and use;
* ``CONNECT`` (https) and absolute-form ``GET`` (http) are the only requests served, so redirects
  and segment URLs on other hosts hit the same check;
* literal private, loopback, link-local and metadata addresses are refused the same way.

Only the connection target is checked. The proxy never inspects TLS. It does not replace a
network egress rule on the ingest workers (see docs/SECURITY.md), which also covers a
build of ffmpeg that ignores the proxy option.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import socket
from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit

from visionpilot_core.netguard import is_blocked_ip

log = logging.getLogger(__name__)

Resolver = Callable[[str, int], Awaitable[list[str]]]

Connector = Callable[[str, int], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]]

MAX_HEAD_BYTES = 16 * 1024
HEAD_TIMEOUT_SECONDS = 10.0
CONNECT_TIMEOUT_SECONDS = 10.0
#: A stream that sends nothing for this long is dropped.
IDLE_TIMEOUT_SECONDS = 60.0
MAX_CONNECTIONS = 512


class Refused(Exception):
    """The request is not allowed. ``status`` is the HTTP status sent back."""

    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason


async def system_resolver(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


async def resolve_public(host: str, port: int, resolver: Resolver) -> str:
    """The IP to connect to. Raises ``Refused`` unless every answer for ``host`` is public."""
    try:
        ipaddress.ip_address(host)
        addresses = [host]
    except ValueError:
        try:
            addresses = await resolver(host, port)
        except OSError:
            raise Refused(502, "host could not be resolved") from None
    if not addresses:
        raise Refused(502, "host could not be resolved")
    # All answers, not only the first: a mixed record set must not smuggle one internal address.
    if any(is_blocked_ip(a) for a in addresses):
        raise Refused(403, "target is not a public address")
    return addresses[0]


def parse_request_head(head: bytes) -> tuple[str, str, int, bytes]:
    """Return ``(method, host, port, upstream_head)``.

    ``upstream_head`` is the request rewritten to origin-form for plain http, and empty for
    CONNECT.
    """
    try:
        text = head.decode("latin-1")
        request_line, _, rest = text.partition("\r\n")
        method, target, version = request_line.split(" ")
    except ValueError:
        raise Refused(400, "malformed request") from None
    if not version.startswith("HTTP/1."):
        raise Refused(400, "unsupported HTTP version")

    if method == "CONNECT":
        host, sep, port_text = target.rpartition(":")
        if not sep or not host:
            raise Refused(400, "CONNECT needs host:port")
        host = host.strip("[]")
        try:
            port = int(port_text)
        except ValueError:
            raise Refused(400, "bad port") from None
        _check_port(port)
        return method, host, port, b""

    try:
        parts = urlsplit(target)
        port = parts.port or 80
    except ValueError:
        raise Refused(400, "malformed URL") from None
    if parts.scheme.lower() != "http" or not parts.hostname:
        # Origin-form requests would be a request to the proxy itself.
        raise Refused(400, "absolute http URL required")
    if parts.username is not None or parts.password is not None:
        raise Refused(400, "credentials in URL are not allowed")
    _check_port(port)
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"
    upstream = f"{method} {path} {version}\r\n{rest}".encode("latin-1")
    return method, parts.hostname, port, upstream


def _check_port(port: int) -> None:
    if not 1 <= port <= 65535:
        raise Refused(400, "bad port")


class EgressProxy:
    def __init__(
        self, *, resolver: Resolver | None = None, connector: Connector | None = None
    ) -> None:
        self._resolver = resolver or system_resolver
        self._connect: Connector = connector or asyncio.open_connection
        self._server: asyncio.Server | None = None
        self._slots = asyncio.Semaphore(MAX_CONNECTIONS)
        self.port = 0

    async def start(self, host: str = "127.0.0.1", port: int = 0) -> None:
        if self._server is not None:
            return
        self._server = await asyncio.start_server(self._handle, host, port)
        self.port = int(self._server.sockets[0].getsockname()[1])

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        upstream_writer: asyncio.StreamWriter | None = None
        try:
            async with self._slots:
                try:
                    raw = await asyncio.wait_for(
                        reader.readuntil(b"\r\n\r\n"), timeout=HEAD_TIMEOUT_SECONDS
                    )
                except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError):
                    raise Refused(400, "bad request") from None
                if len(raw) > MAX_HEAD_BYTES:
                    raise Refused(431, "request head too large")
                method, host, port, upstream_head = parse_request_head(raw)
                ip = await resolve_public(host, port, self._resolver)
                try:
                    upstream_reader, connected = await asyncio.wait_for(
                        self._connect(ip, port), timeout=CONNECT_TIMEOUT_SECONDS
                    )
                except (OSError, TimeoutError):
                    raise Refused(502, "connect failed") from None
                upstream_writer = connected
                if method == "CONNECT":
                    writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    await writer.drain()
                else:
                    upstream_writer.write(upstream_head)
                    await upstream_writer.drain()
                await asyncio.gather(_pipe(reader, upstream_writer), _pipe(upstream_reader, writer))
        except Refused as refusal:
            log.info("egress proxy refused request: %s", refusal.reason)
            with contextlib.suppress(OSError):
                writer.write(
                    f"HTTP/1.1 {refusal.status} {refusal.reason}\r\n"
                    "Connection: close\r\nContent-Length: 0\r\n\r\n".encode("latin-1")
                )
                await writer.drain()
        except (OSError, asyncio.CancelledError):
            pass
        finally:
            for w in (writer, upstream_writer):
                if w is not None:
                    with contextlib.suppress(Exception):
                        w.close()


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            chunk = await asyncio.wait_for(reader.read(65536), timeout=IDLE_TIMEOUT_SECONDS)
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()
    except (OSError, TimeoutError):
        pass
    finally:
        with contextlib.suppress(Exception):
            writer.close()


async def serve_forever(host: str, port: int) -> None:
    proxy = EgressProxy()
    await proxy.start(host, port)
    log.info("egress proxy listening on %s:%d", host, proxy.port)
    try:
        await asyncio.Event().wait()
    finally:
        await proxy.close()


def main() -> None:  # pragma: no cover - process entry point
    """Standalone shared proxy: ``EGRESS_PROXY_HOST`` (default 0.0.0.0), ``EGRESS_PROXY_PORT``."""
    import os

    logging.basicConfig(level=logging.INFO)
    asyncio.run(
        serve_forever(
            os.getenv("EGRESS_PROXY_HOST", "0.0.0.0"),  # noqa: S104 - pod network only
            int(os.getenv("EGRESS_PROXY_PORT", "3128")),
        )
    )


if __name__ == "__main__":  # pragma: no cover
    main()
