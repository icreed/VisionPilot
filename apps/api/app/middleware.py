"""ASGI middleware: security headers, request body limit, rate limiting.

Written as plain ASGI (not ``BaseHTTPMiddleware``) so streaming responses and body counting work
without buffering.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass, field

import jwt
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from visionpilot_core.telemetry import HTTP_LATENCY, HTTP_REQUESTS

from .clientip import Network, resolve_client_ip
from .security import decode_access_token
from .services.ratelimit import RateLimiter

log = logging.getLogger(__name__)

_DOCS_PATHS = ("/api/docs", "/api/openapi.json")

SECURITY_HEADERS: dict[bytes, bytes] = {
    b"x-content-type-options": b"nosniff",
    b"referrer-policy": b"no-referrer",
    b"permissions-policy": b"camera=(), microphone=(), geolocation=(), payment=()",
    b"strict-transport-security": b"max-age=63072000; includeSubDomains",
    b"x-frame-options": b"DENY",
    b"cross-origin-resource-policy": b"same-site",
}
API_CSP = b"default-src 'none'; frame-ancestors 'none'; base-uri 'none'"


class SecurityHeadersMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        is_docs = path.startswith(_DOCS_PATHS)

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = message.setdefault("headers", [])
                present = {k.lower() for k, _ in headers}
                for name, value in SECURITY_HEADERS.items():
                    if name not in present:
                        headers.append((name, value))
                # Swagger UI loads scripts from a CDN, so the strict API policy would blank it.
                if not is_docs and b"content-security-policy" not in present:
                    headers.append((b"content-security-policy", API_CSP))
                if b"cache-control" not in present:
                    headers.append((b"cache-control", b"no-store"))
            await send(message)

        await self.app(scope, receive, send_wrapper)


async def _json_response(
    send: Send, status: int, body: dict, extra: list[tuple[bytes, bytes]] | None = None
) -> None:
    payload = json.dumps(body).encode()
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(payload)).encode()),
        *(extra or []),
    ]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": payload})


class _BodyTooLarge(Exception):
    pass


class BodySizeLimitMiddleware:
    """Reject oversized bodies with 413, by Content-Length and by counting streamed bytes."""

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        declared = dict(scope.get("headers", [])).get(b"content-length")
        if declared is not None:
            try:
                too_big = int(declared) > self.max_bytes
            except ValueError:
                too_big = True
            if too_big:
                await _json_response(send, 413, {"message": "Request body too large"})
                return

        received = 0
        started = False

        async def counting_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    raise _BodyTooLarge
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, counting_receive, tracking_send)
        except _BodyTooLarge:
            if not started:
                await _json_response(send, 413, {"message": "Request body too large"})


@dataclass(slots=True)
class RateLimitConfig:
    enabled: bool = True
    #: Login, refresh and other credential routes, per client IP.
    auth_limit: int = 20
    auth_window: float = 60.0
    #: All other state-changing requests, per client.
    write_limit: int = 300
    write_window: float = 60.0
    #: Parsed TRUSTED_PROXIES. Empty means X-Forwarded-For is ignored.
    trusted_proxies: tuple[Network, ...] = field(default_factory=tuple)


_AUTH_PATH = re.compile(
    r"^/api/(auth/(login|refresh|invites/accept|password-reset/(request|confirm)"
    r"|email-verification/confirm)|devices/claim)$"
)
_MEDIA_HOOK_PATH = "/api/media/auth"
_WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _client_ip(scope: Scope, trusted: tuple[Network, ...]) -> str:
    headers = dict(scope.get("headers", []))
    forwarded = headers.get(b"x-forwarded-for")
    client = scope.get("client")
    peer = client[0] if client else None
    resolved = resolve_client_ip(peer, forwarded.decode("latin-1") if forwarded else None, trusted)
    return resolved or "unknown"


def _write_bucket_owner(authorization: bytes, ip: str) -> str:
    """Bucket by credential only when it is a valid access token.

    An unverified header would let a caller rotate junk bearer values to mint a fresh bucket per
    request, so anything that fails verification is bucketed by IP instead.
    """
    scheme, _, token = authorization.decode("latin-1").partition(" ")
    if scheme.lower() == "bearer" and token:
        try:
            decode_access_token(token.strip())
        except (jwt.PyJWTError, KeyError, ValueError):
            return ip
        return hashlib.sha256(authorization).hexdigest()[:16]
    return ip


class RateLimitMiddleware:
    """Sliding-window limits on auth routes (fail closed) and write routes (fail open)."""

    def __init__(self, app: ASGIApp, limiter: RateLimiter, config: RateLimitConfig) -> None:
        self.app = app
        self.limiter = limiter
        self.config = config

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not self.config.enabled:
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "GET")
        path = scope.get("path", "")
        cfg = self.config
        ip = _client_ip(scope, cfg.trusted_proxies)

        decision = None
        if _AUTH_PATH.match(path):
            decision = await self.limiter.check(
                f"auth:{ip}", cfg.auth_limit, cfg.auth_window, fail_closed=True
            )
        elif path == _MEDIA_HOOK_PATH:
            # Called by MediaMTX from one address. The handler rate limits failures per
            # end-user address, so a flood at the media server cannot exhaust a shared bucket.
            pass
        elif method in _WRITE_METHODS and path.startswith("/api/"):
            # Bucket by credential when present so one noisy user behind a shared NAT does not
            # starve colleagues; the token is hashed so it never sits in limiter storage.
            auth = dict(scope.get("headers", [])).get(b"authorization", b"")
            who = _write_bucket_owner(auth, ip)
            decision = await self.limiter.check(
                f"write:{who}", cfg.write_limit, cfg.write_window, fail_closed=False
            )

        if decision is not None and not decision.allowed:
            log.warning("rate limit hit path=%s ip=%s", path, ip)
            await _json_response(
                send,
                429,
                {"message": "Too many requests"},
                [(b"retry-after", str(decision.retry_after).encode())],
            )
            return

        await self.app(scope, receive, send)


#: Prefixes the routers are included under. FastAPI reports a route's path relative to its
#: include prefix, so the prefix is put back from this fixed list (never from the request).
_ROUTE_PREFIXES = ("/api/public", "/api", "")


def _route_template(scope: Scope) -> str:
    route = scope.get("route")
    relative = getattr(route, "path", None)
    regex = getattr(route, "path_regex", None)
    if not relative or regex is None:
        return "unmatched"
    path = str(scope.get("path", ""))
    for prefix in _ROUTE_PREFIXES:
        if path.startswith(prefix) and regex.match(path[len(prefix) :]):
            return f"{prefix}{relative}"
    return str(relative)


class MetricsMiddleware:
    """Counts requests and times them, labelled by route template.

    The template (``/api/events/{event_id}``) bounds label cardinality. A request that matched no
    route is recorded as ``unmatched`` rather than with its raw path, which a scanner could use
    to grow the series without limit.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("path") == "/metrics":
            await self.app(scope, receive, send)
            return
        started = time.perf_counter()
        status_code = 500

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            template = _route_template(scope)
            method = str(scope.get("method", "GET"))
            HTTP_REQUESTS.inc(method=method, route=template, status=str(status_code))
            HTTP_LATENCY.observe(time.perf_counter() - started, method=method, route=template)
