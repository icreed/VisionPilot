"""BLE gateway and local MQTT gateway: interfaces plus the bridging logic.

The radio and broker clients are behind small protocols so the logic is testable with fakes.
Real clients live in ``mqtt_client.py`` (aiomqtt) and ``ble.py`` (bleak). Neither has been run
against a broker or a BLE adapter (see docs/HARDWARE.md status).

Rules both bridges follow:

- State goes up, commands come down, and only state is ever queued (``StateQueue``).
- Local devices keep working while the cloud is unreachable: ``pump`` never touches the
  network, it only reads the local side and queues.
- Commands are forwarded only after signature verification (``CommandForwarder``).
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Protocol

from visionpilot_core.devices import topics

from .commands import CommandForwarder
from .state_queue import QueueRefused, StateQueue


@dataclass(frozen=True, slots=True)
class LocalMessage:
    topic: str
    payload: bytes


class MqttGateway(Protocol):
    """Local broker or bridge on the LAN."""

    async def poll(self) -> list[LocalMessage]:
        """Messages published by local devices since the last call."""
        ...

    async def publish(self, topic: str, payload: bytes) -> None: ...


class LocalMqttBridge:
    """Local MQTT gateway: queue device state for the cloud, deliver verified commands."""

    def __init__(
        self, gateway: MqttGateway, queue: StateQueue, forwarder: CommandForwarder, org_id: str
    ) -> None:
        self._gateway = gateway
        self._queue = queue
        self._forwarder = forwarder
        self._org_id = org_id
        self.refused = 0

    async def pump(self) -> int:
        """Move local device messages into the queue. Works with no internet. Returns count."""
        queued = 0
        for message in await self._gateway.poll():
            try:
                self._queue.put(message.topic, message.payload, received_at=int(time.time()))
            except QueueRefused:
                self.refused += 1
                continue
            queued += 1
        return queued

    async def deliver(self, device_id: str, payload: bytes) -> None:
        """``DeviceSink`` for the command forwarder: publish to the device's command topic."""
        await self._gateway.publish(topics.cmd_topic(self._org_id, device_id), payload)


@dataclass(frozen=True, slots=True)
class BleAdvert:
    address: str
    name: str | None
    rssi: int


@dataclass(frozen=True, slots=True)
class BleReading:
    address: str
    device_id: str
    values: dict[str, float | bool]
    #: The device's own signed state report, when it provides one. The cloud only accepts
    #: device-signed state, so a reading without ``raw`` is queued but dropped by the cloud.
    raw: bytes | None = None


class BleGateway(Protocol):
    async def scan(self, seconds: float) -> list[BleAdvert]: ...

    async def provision(self, address: str, setup_code: str, payload: bytes) -> bool:
        """Write Wi-Fi credentials and org binding to an unboxed device. True on success."""
        ...

    async def read(self, address: str) -> BleReading | None: ...


class BleBridge:
    """BLE gateway: provision nearby devices and relay sensor readings as state."""

    def __init__(self, gateway: BleGateway, queue: StateQueue, org_id: str) -> None:
        self._gateway = gateway
        self._queue = queue
        self._org_id = org_id

    async def discover(self, seconds: float = 5.0) -> list[BleAdvert]:
        return await self._gateway.scan(seconds)

    async def provision(self, address: str, setup_code: str, payload: bytes) -> bool:
        return await self._gateway.provision(address, setup_code, payload)

    async def relay_reading(self, address: str) -> bool:
        """Read one sensor and queue it as state. False when there was no reading."""
        reading = await self._gateway.read(address)
        if reading is None:
            return False
        topic = topics.topic(self._org_id, reading.device_id, topics.STATE)
        body = reading.raw or json.dumps(reading.values, sort_keys=True).encode()
        self._queue.put(topic, body, received_at=int(time.time()))
        return True
