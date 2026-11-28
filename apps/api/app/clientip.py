"""Client IP resolution that only trusts ``X-Forwarded-For`` from configured proxies.

The header is client-controlled. It is honoured only when the direct peer is inside
``TRUSTED_PROXIES``; the chain is then walked right to left and the first address that is not
itself a trusted proxy is the client. With no trusted proxies configured the socket peer is used.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Iterable

Network = ipaddress.IPv4Network | ipaddress.IPv6Network


def parse_networks(values: Iterable[str]) -> tuple[Network, ...]:
    return tuple(ipaddress.ip_network(v.strip(), strict=False) for v in values if v.strip())


def _parse(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(value.strip())
    except ValueError:
        return None


def _trusted(value: str, trusted: tuple[Network, ...]) -> bool:
    addr = _parse(value)
    return addr is not None and any(addr in net for net in trusted)


def resolve_client_ip(
    peer: str | None, forwarded: str | None, trusted: tuple[Network, ...]
) -> str | None:
    if not peer or not trusted or not forwarded or not _trusted(peer, trusted):
        return peer
    for hop in reversed([h.strip() for h in forwarded.split(",") if h.strip()]):
        if _parse(hop) is None:
            # Garbage in the chain: stop trusting it and fall back to the proxy address.
            return peer
        if not _trusted(hop, trusted):
            return hop
    return peer
