"""ONVIF discovery for the API host's own network, plus paging and the per-org result cache.

The probe, the parsing and every safety rule live in ``visionpilot_core.onvif_discovery`` so the
on-site connector runs the identical code. See that module for the safety properties.
"""

from __future__ import annotations

import time

from visionpilot_core.onvif_discovery import (
    MAX_DATAGRAM,
    MAX_FIELD,
    MAX_RESULTS,
    MULTICAST_GROUP,
    NS_SOAP,
    NS_WSA,
    NS_WSD,
    PORT,
    DiscoveredCamera,
    _key,
    build_probe,
    parse_probe_matches,
    probe,
)

__all__ = [
    "MAX_DATAGRAM",
    "MAX_FIELD",
    "MAX_RESULTS",
    "MULTICAST_GROUP",
    "NS_SOAP",
    "NS_WSA",
    "NS_WSD",
    "PORT",
    "DiscoveredCamera",
    "build_probe",
    "discover_cached",
    "page",
    "parse_probe_matches",
    "probe",
]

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
