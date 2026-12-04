"""Run WS-Discovery scans the cloud asks for and return the result over the signed channel.

The cloud cannot reach the site's multicast domain, so the scan runs here. The request arrives
in a signed poll reply, the probe and the parsing are the shared
``visionpilot_core.onvif_discovery`` code, and the result goes back in a signed upload. Only
addresses, ONVIF service URLs and the names a camera announces leave the site. Nothing is
fetched from a camera.

The multicast probe itself is not exercised by the tests (no network); see docs/VERIFICATION.md.
Tests use a fake prober with canned WS-Discovery replies.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Protocol

from visionpilot_core import connector as proto
from visionpilot_core.onvif_discovery import DiscoveredCamera, probe

from .cloud import CloudError

log = logging.getLogger(__name__)

Prober = Callable[[float], Awaitable[list[DiscoveredCamera]]]


class DiscoveryCloud(Protocol):
    async def poll_discovery(self) -> list[proto.DiscoveryRequest]: ...

    async def upload_discovery_results(
        self, request_id: str, items: list[proto.DiscoveredItem]
    ) -> int: ...


def to_item(camera: DiscoveredCamera) -> proto.DiscoveredItem:
    return proto.DiscoveredItem(
        address=camera.address,
        xaddrs=list(camera.xaddrs),
        urn=camera.urn,
        name=camera.name,
        hardware=camera.hardware,
        location=camera.location,
    )


class DiscoveryRunner:
    def __init__(self, cloud: DiscoveryCloud, prober: Prober | None = None) -> None:
        self._cloud = cloud
        self._probe: Prober = prober or probe
        self.scans = 0

    async def run_once(self) -> int:
        """Poll for scan requests, run each and upload its result. Returns scans completed."""
        try:
            requests = await self._cloud.poll_discovery()
        except CloudError as exc:
            log.warning("discovery poll failed: %s", exc)
            return 0
        done = 0
        for request in requests:
            try:
                cameras = await self._probe(float(request.listen_seconds))
            except Exception as exc:  # noqa: BLE001 - a failed scan still answers, with nothing
                log.warning("discovery scan failed: %s", exc.__class__.__name__)
                cameras = []
            try:
                await self._cloud.upload_discovery_results(
                    request.request_id, [to_item(c) for c in cameras]
                )
            except CloudError as exc:
                log.warning("discovery upload failed: %s", exc)
                continue
            done += 1
        self.scans += done
        return done
