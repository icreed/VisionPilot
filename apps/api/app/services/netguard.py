"""SSRF guard for any server-side request to a user-supplied URL (webhooks, connector).

Usage: ``target = await resolve_public_url(url)`` then connect to ``target.ip`` while sending
``Host: target.host``. Connecting to the vetted IP, not re-resolving the name, closes the
DNS-rebinding gap between check and use. Redirects must be disabled or each hop re-validated
through this module. Callers also need their own timeout and response size cap
(``DEFAULT_TIMEOUT_SECONDS``, ``DEFAULT_MAX_BYTES``).

Blocked: loopback, private, link-local (including the 169.254.169.254 metadata address),
multicast, reserved, unspecified and carrier-grade NAT ranges, for IPv4 and IPv6, plus IPv4
mapped into IPv6. URLs with userinfo are rejected.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

DEFAULT_TIMEOUT_SECONDS = 5.0
DEFAULT_MAX_BYTES = 1_000_000
DEFAULT_SCHEMES = frozenset({"https"})

_CGNAT = ipaddress.ip_network("100.64.0.0/10")

Resolver = Callable[[str, int], Awaitable[list[str]]]


class UnsafeUrl(ValueError):
    """The URL is not allowed as an outbound target."""


@dataclass(frozen=True, slots=True)
class PinnedTarget:
    url: str
    scheme: str
    host: str
    port: int
    ip: str

    @property
    def host_header(self) -> str:
        default = 443 if self.scheme == "https" else 80
        return self.host if self.port == default else f"{self.host}:{self.port}"


def is_blocked_ip(value: str) -> bool:
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if isinstance(ip, ipaddress.IPv6Address) and ip.sixtofour is not None:
        if is_blocked_ip(str(ip.sixtofour)):
            return True
    return (
        ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or (isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT)
    )


async def _system_resolver(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


async def resolve_public_url(
    url: str,
    *,
    schemes: frozenset[str] = DEFAULT_SCHEMES,
    resolver: Resolver | None = None,
) -> PinnedTarget:
    """Validate ``url`` and return a target pinned to a vetted public IP."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise UnsafeUrl("malformed URL") from None

    if parts.scheme.lower() not in schemes:
        raise UnsafeUrl(f"scheme {parts.scheme!r} is not allowed")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise UnsafeUrl("credentials in URL are not allowed")
    host = parts.hostname
    if not host:
        raise UnsafeUrl("missing host")

    scheme = parts.scheme.lower()
    port = port or (443 if scheme == "https" else 80)

    # A literal IP needs no DNS, and must pass the same check.
    try:
        ipaddress.ip_address(host)
        addresses = [host]
    except ValueError:
        try:
            addresses = await (resolver or _system_resolver)(host, port)
        except OSError:
            raise UnsafeUrl("host could not be resolved") from None

    if not addresses:
        raise UnsafeUrl("host could not be resolved")
    # Every answer must be public. Checking only the first lets a mixed record set smuggle one
    # internal address past the guard.
    for address in addresses:
        if is_blocked_ip(address):
            raise UnsafeUrl("target resolves to a non-public address")

    return PinnedTarget(url=url, scheme=scheme, host=host, port=port, ip=addresses[0])
