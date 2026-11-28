"""Outbound HTTP to a user-supplied URL, behind the SSRF guard.

Every request goes through :func:`netguard.resolve_public_url`, connects to the vetted IP (not
a second DNS lookup, which closes the rebinding gap), keeps the original host for the ``Host``
header and for TLS server name verification, refuses redirects, has a hard timeout and caps the
response size. Used by the third-party device adapters.
"""

from __future__ import annotations

from urllib.parse import urlsplit, urlunsplit

import httpx
from visionpilot_core.devices.adapters import HttpRequest, HttpResponse, UnsafeTarget

from .netguard import (
    DEFAULT_MAX_BYTES,
    DEFAULT_SCHEMES,
    DEFAULT_TIMEOUT_SECONDS,
    Resolver,
    UnsafeUrl,
    resolve_public_url,
)


class ResponseTooLarge(Exception):
    pass


async def safe_request(
    request: HttpRequest,
    *,
    timeout_s: float = DEFAULT_TIMEOUT_SECONDS,
    max_bytes: int = DEFAULT_MAX_BYTES,
    resolver: Resolver | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    schemes: frozenset[str] = DEFAULT_SCHEMES,
) -> HttpResponse:
    """Send ``request``. Raises :class:`UnsafeTarget` if the guard refuses the URL."""
    try:
        target = await resolve_public_url(request.url, resolver=resolver, schemes=schemes)
    except UnsafeUrl as exc:
        raise UnsafeTarget(str(exc)) from exc

    parts = urlsplit(request.url)
    ip_host = f"[{target.ip}]" if ":" in target.ip else target.ip
    netloc = f"{ip_host}:{target.port}"
    pinned_url = urlunsplit((parts.scheme, netloc, parts.path or "/", parts.query, ""))

    headers = dict(request.headers)
    # Caller headers must not redirect the request to a different virtual host.
    for name in list(headers):
        if name.lower() == "host":
            del headers[name]
    headers["Host"] = target.host_header

    async with httpx.AsyncClient(
        timeout=timeout_s, follow_redirects=False, transport=transport, trust_env=False
    ) as client:
        async with client.stream(
            request.method,
            pinned_url,
            headers=headers,
            content=request.body,
            # TLS server name and certificate check use the original hostname.
            extensions={"sni_hostname": target.host},
        ) as response:
            chunks: list[bytes] = []
            size = 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > max_bytes:
                    raise ResponseTooLarge(f"response exceeds {max_bytes} bytes")
                chunks.append(chunk)
            return HttpResponse(status=response.status_code, body=b"".join(chunks))
