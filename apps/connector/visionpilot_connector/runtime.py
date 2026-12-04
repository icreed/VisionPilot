"""Runtime: wires heartbeat, command polling, local gateways, relays and offline queues.

Everything is outbound. A cloud failure never stops the local side: devices keep publishing to
the local broker, state keeps queueing on disk, and relays keep running on their last known
assignment. Commands that arrive are verified and forwarded once, and are never queued.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable

from visionpilot_core import connector as proto

from .agent import Agent
from .cloud import CloudApi, CloudError
from .commands import CommandForwarder
from .discovery import DiscoveryRunner
from .gateways import BleBridge, LocalMqttBridge
from .relay import RtspRelay
from .state_queue import StateQueue
from .uploader import QueuedUploader

log = logging.getLogger(__name__)


class Runtime:
    def __init__(  # noqa: PLR0913
        self,
        *,
        cloud: CloudApi,
        agent: Agent,
        queue: StateQueue,
        forwarder: CommandForwarder,
        uploader: QueuedUploader | None = None,
        relay: RtspRelay | None = None,
        mqtt: LocalMqttBridge | None = None,
        ble: BleBridge | None = None,
        ble_addresses: list[str] | None = None,
        poll_interval_s: float = 2.0,
        ble_interval_s: float = 30.0,
        keys_interval_s: float | None = None,
        discovery: DiscoveryRunner | None = None,
        discovery_interval_s: float = 10.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.cloud = cloud
        self.agent = agent
        self.queue = queue
        self.forwarder = forwarder
        self.uploader = uploader
        self.relay = relay
        self.mqtt = mqtt
        self.ble = ble
        self._ble_addresses = ble_addresses or []
        self._poll_interval = poll_interval_s
        self._ble_interval = ble_interval_s
        self._keys_interval = keys_interval_s
        self.discovery = discovery
        self._discovery_interval = discovery_interval_s
        self._cloud_key_devices: set[str] = set()
        self._clock = clock
        self._relays: dict[str, tuple[str, asyncio.Task[None]]] = {}
        self.forwarded = 0
        self.dropped_commands = 0

    # ------------------------------------------------------------ one step each (testable)

    async def poll_commands_once(self) -> int:
        """Fetch waiting commands and forward the verified ones. Returns the number forwarded."""
        try:
            commands = await self.cloud.poll_commands()
        except CloudError as exc:
            log.warning("command poll failed: %s", exc)
            return 0
        forwarded = 0
        for command in commands:
            try:
                rejection = await self.forwarder.handle(command.payload)
            except Exception as exc:  # noqa: BLE001 - local broker down: the command is lost
                log.warning(
                    "command %s not delivered: %s", command.command_id, exc.__class__.__name__
                )
                self.dropped_commands += 1
                continue
            if rejection is None:
                forwarded += 1
            else:
                self.dropped_commands += 1
        self.forwarded += forwarded
        return forwarded

    async def discovery_once(self) -> int:
        """Run the scans the cloud asked for. Returns how many were completed."""
        if self.discovery is None:
            return 0
        return await self.discovery.run_once()

    async def sync_keys_once(self) -> int:
        """Refresh device keys from the cloud. Returns how many devices were updated.

        Devices that came from the cloud earlier and are no longer listed are forgotten, so a
        revoked or unbound device stops being commandable. On failure the old keys stay.
        """
        try:
            keys = await self.cloud.fetch_device_keys()
        except CloudError as exc:
            log.warning("device key sync failed: %s", exc)
            return 0
        self.forwarder.forget(self._cloud_key_devices - set(keys))
        self.forwarder.update_keys(keys)
        self._cloud_key_devices = set(keys)
        return len(keys)

    async def local_once(self) -> int:
        """Pump local devices into the queue, then send the queue and frames if the cloud is up."""
        if self.mqtt is not None:
            await self.mqtt.pump()
        sent = 0
        if self.agent.online:
            sent = await self.queue.flush(self.cloud.upload_state)
            if self.uploader is not None:
                await self.uploader.drain()
        return sent

    async def ble_once(self) -> int:
        if self.ble is None:
            return 0
        relayed = 0
        for address in self._ble_addresses:
            if await self.ble.relay_reading(address):
                relayed += 1
        return relayed

    def sync_relays(self) -> None:
        """Start a relay task per assigned camera and stop those no longer assigned."""
        if self.relay is None:
            return
        wanted = {s.source_id: s for s in self.agent.sources}
        for source_id in list(self._relays):
            url, task = self._relays[source_id]
            if source_id not in wanted or wanted[source_id].url != url or task.done():
                task.cancel()
                del self._relays[source_id]
        for source_id, source in wanted.items():
            if source_id not in self._relays:
                self._relays[source_id] = (
                    source.url,
                    asyncio.create_task(self._relay_forever(source), name=f"relay-{source_id}"),
                )

    async def _relay_forever(self, source: proto.AssignedSource) -> None:
        assert self.relay is not None
        while True:
            try:
                stats = await self.relay.run_source(source, clock=self._clock)
                log.info("relay %s ended: %s", source.source_id, stats)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - one camera must not stop the others
                log.warning("relay %s failed: %s", source.source_id, exc.__class__.__name__)
            await asyncio.sleep(5.0)

    # ------------------------------------------------------------ loops

    async def _every(
        self, interval: float, stop: asyncio.Event, step: Callable[[], Awaitable[object]]
    ) -> None:
        while not stop.is_set():
            try:
                await step()
            except Exception as exc:  # noqa: BLE001 - a loop must survive any one failure
                log.warning(
                    "%s failed: %s", getattr(step, "__name__", "step"), exc.__class__.__name__
                )
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=interval)

    async def run(self, stop: asyncio.Event) -> None:
        async def relays() -> None:
            self.sync_relays()

        tasks = [
            asyncio.create_task(self.agent.run(stop)),
            asyncio.create_task(self._every(self._poll_interval, stop, self.poll_commands_once)),
            asyncio.create_task(self._every(1.0, stop, self.local_once)),
            asyncio.create_task(self._every(5.0, stop, relays)),
        ]
        if self._keys_interval is not None:
            tasks.append(
                asyncio.create_task(self._every(self._keys_interval, stop, self.sync_keys_once))
            )
        if self.discovery is not None:
            tasks.append(
                asyncio.create_task(
                    self._every(self._discovery_interval, stop, self.discovery_once)
                )
            )
        if self.ble is not None and self._ble_addresses:
            tasks.append(asyncio.create_task(self._every(self._ble_interval, stop, self.ble_once)))
        try:
            await stop.wait()
        finally:
            for _, task in self._relays.values():
                task.cancel()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
