"""ONVIF discovery over WS-Discovery (UDP multicast 239.255.255.250:3702).

Multicast only reaches the local network segment. An API running in a cloud VPC discovers
nothing; the probe is useful when the API runs on the same LAN as the cameras, and the
parsing and filtering here are written so the on-site connector can reuse them unchanged.

Safety properties, all covered by tests on canned XML:

* A reply is parsed only if it has no DOCTYPE or ENTITY declaration (XML entity expansion).
* A reply is limited to ``MAX_DATAGRAM`` bytes and a probe to ``MAX_RESULTS`` devices.
* Every XAddr must be http or https and its host must be the IP literal the datagram came
  from. A camera cannot point us at a third host, so discovery cannot be used to make the
  server talk to an address the sender does not own.
* Nothing is fetched here. The caller only gets addresses back.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import time
import uuid
import xml.etree.ElementTree as ET  # noqa: S405 - DOCTYPE and ENTITY are rejected first
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

MULTICAST_GROUP = "239.255.255.250"
PORT = 3702
MAX_DATAGRAM = 65_535
MAX_RESULTS = 256
MAX_FIELD = 200

NS_SOAP = "http://www.w3.org/2003/05/soap-envelope"
NS_WSA = "http://schemas.xmlsoap.org/ws/2004/08/addressing"
NS_WSD = "http://schemas.xmlsoap.org/ws/2005/04/discovery"

_FORBIDDEN = re.compile(rb"<!\s*(DOCTYPE|ENTITY)", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class DiscoveredCamera:
    address: str  # IP literal of the responder, also the pagination key
    xaddrs: tuple[str, ...]
    urn: str | None
    name: str | None
    hardware: str | None
    location: str | None


def build_probe(message_id: str | None = None) -> bytes:
    """WS-Discovery Probe for ONVIF network video transmitters."""
    mid = message_id or f"uuid:{uuid.uuid4()}"
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<e:Envelope xmlns:e="{NS_SOAP}" xmlns:w="{NS_WSA}" xmlns:d="{NS_WSD}" '
        'xmlns:dn="http://www.onvif.org/ver10/network/wsdl">'
        "<e:Header>"
        f"<w:MessageID>{mid}</w:MessageID>"
        "<w:To>urn:schemas-xmlsoap-org:ws:2005:04:discovery</w:To>"
        "<w:Action>http://schemas.xmlsoap.org/ws/2005/04/discovery/Probe</w:Action>"
        "</e:Header>"
        "<e:Body><d:Probe><d:Types>dn:NetworkVideoTransmitter</d:Types></d:Probe></e:Body>"
        "</e:Envelope>"
    ).encode()


def _scope_value(scopes: list[str], prefix: str) -> str | None:
    for scope in scopes:
        if scope.lower().startswith(prefix):
            value = unquote(scope[len(prefix) :]).strip()
            return value[:MAX_FIELD] or None
    return None


def parse_probe_matches(payload: bytes, sender_ip: str) -> DiscoveredCamera | None:
    """Parse one ProbeMatches datagram. Returns ``None`` for anything not acceptable."""
    if len(payload) > MAX_DATAGRAM or _FORBIDDEN.search(payload):
        return None
    try:
        ipaddress.ip_address(sender_ip)
        root = ET.fromstring(payload)  # noqa: S314 - see module docstring
    except (ET.ParseError, ValueError):
        return None

    match = root.find(f".//{{{NS_WSD}}}ProbeMatch")
    if match is None:
        return None

    safe: list[str] = []
    xaddrs_text = match.findtext(f"{{{NS_WSD}}}XAddrs") or ""
    for candidate in xaddrs_text.split()[:8]:
        try:
            parts = urlsplit(candidate)
            host = parts.hostname
            parts.port  # noqa: B018 - raises ValueError when malformed
        except ValueError:
            continue
        if parts.scheme not in ("http", "https") or parts.username or not host:
            continue
        # Compare as addresses so "::1" style spellings and case do not matter.
        try:
            if ipaddress.ip_address(host) != ipaddress.ip_address(sender_ip):
                continue
        except ValueError:
            continue
        safe.append(candidate[:500])
    if not safe:
        return None

    scopes = (match.findtext(f"{{{NS_WSD}}}Scopes") or "").split()
    urn = match.findtext(f"{{{NS_WSA}}}EndpointReference/{{{NS_WSA}}}Address")
    return DiscoveredCamera(
        address=str(ipaddress.ip_address(sender_ip)),
        xaddrs=tuple(safe),
        urn=urn.strip()[:MAX_FIELD] if urn else None,
        name=_scope_value(scopes, "onvif://www.onvif.org/name/"),
        hardware=_scope_value(scopes, "onvif://www.onvif.org/hardware/"),
        location=_scope_value(scopes, "onvif://www.onvif.org/location/"),
    )


def _key(address: str) -> tuple[int, int]:
    ip = ipaddress.ip_address(address)
    return (ip.version, int(ip))


class _Collector(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.found: dict[str, DiscoveredCamera] = {}

    def datagram_received(self, data: bytes, addr: tuple) -> None:  # type: ignore[type-arg]
        if len(self.found) >= MAX_RESULTS:
            return
        camera = parse_probe_matches(data, addr[0])
        if camera is not None:
            self.found.setdefault(camera.address, camera)


async def probe(listen_seconds: float = 3.0) -> list[DiscoveredCamera]:
    """Send one probe and collect replies for ``listen_seconds`` seconds, sorted by address.

    Not exercised against a real network in tests; only the parsing is.
    """
    loop = asyncio.get_running_loop()
    collector = _Collector()
    transport, _ = await loop.create_datagram_endpoint(lambda: collector, local_addr=("0.0.0.0", 0))  # noqa: S104
    try:
        transport.sendto(build_probe(), (MULTICAST_GROUP, PORT))
        await asyncio.sleep(listen_seconds)
    finally:
        transport.close()
    return sorted(collector.found.values(), key=lambda c: _key(c.address))


# ---------------------------------------------------------------- per-org result cache

_CACHE_TTL = 60.0
_cache: dict[str, tuple[float, list[DiscoveredCamera]]] = {}


async def discover_cached(
    org_id: str, *, refresh: bool = False, prober=None
) -> list[DiscoveredCamera]:
    """Probing takes seconds, so pages of one scan reuse the same result for a minute."""
    now = time.monotonic()
    hit = _cache.get(org_id)
    if hit is not None and not refresh and now - hit[0] < _CACHE_TTL:
        return hit[1]
    found = await (prober or probe)()
    if len(_cache) > 1000:
        _cache.clear()
    _cache[org_id] = (now, found)
    return found


def page(
    cameras: list[DiscoveredCamera], *, after: str | None, limit: int
) -> tuple[list[DiscoveredCamera], str | None]:
    """Keyset page over the address order. ``after`` is the last address of the prior page."""
    items = cameras
    if after is not None:
        try:
            marker = _key(after)
        except ValueError:
            raise ValueError("invalid cursor") from None
        items = [c for c in cameras if _key(c.address) > marker]
    chunk = items[:limit]
    next_cursor = chunk[-1].address if len(items) > limit and chunk else None
    return chunk, next_cursor
