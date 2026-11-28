"""Address classification shared by the API SSRF guard and the ingest egress proxy.

Blocked: loopback, private, link-local (including the 169.254.169.254 metadata address),
multicast, reserved, unspecified and carrier-grade NAT ranges, for IPv4 and IPv6, plus IPv4
mapped into IPv6 and 6to4.
"""

from __future__ import annotations

import ipaddress

_CGNAT = ipaddress.ip_network("100.64.0.0/10")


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
