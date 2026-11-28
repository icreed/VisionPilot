"""Bounded queue of device state waiting for the cloud. State only, never commands.

Used while the internet is down. Two guards keep commands out: the topic leaf must be one a
device publishes (``state``, ``ack``, ``hb``, ``lwt``), and a payload shaped like a command
envelope is refused even under a state topic. There is no method that returns anything but
queued state, so flushing after an outage cannot replay a command.

The queue is in memory. A connector restart during an outage loses queued state; devices
republish state and heartbeats, so the cloud converges. Persisting the queue is not done.
"""

from __future__ import annotations

import json
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from pydantic import ValidationError
from visionpilot_core.devices import topics
from visionpilot_core.devices.protocol import CommandEnvelope


class QueueRefused(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class StateItem:
    org_id: str
    device_id: str
    leaf: str
    payload: bytes
    received_at: int


class StateQueue:
    def __init__(self, max_items: int = 5000) -> None:
        self._items: deque[StateItem] = deque()
        self._max = max_items
        self.dropped = 0

    def __len__(self) -> int:
        return len(self._items)

    def put(self, topic: str, payload: bytes, *, received_at: int) -> StateItem:
        parsed = topics.parse_topic(topic)
        if parsed is None:
            raise QueueRefused("not a device state topic")
        if _looks_like_command(payload):
            raise QueueRefused("payload is a command, not state")
        item = StateItem(parsed.org_id, parsed.device_id, parsed.leaf, payload, received_at)
        if len(self._items) >= self._max:
            self._items.popleft()  # drop the oldest: newer state supersedes it
            self.dropped += 1
        self._items.append(item)
        return item

    async def flush(
        self, send: Callable[[list[StateItem]], Awaitable[None]], *, batch: int = 100
    ) -> int:
        """Send in order. A failed batch stays queued. Returns the number sent."""
        sent = 0
        while self._items:
            chunk = [self._items[i] for i in range(min(batch, len(self._items)))]
            try:
                await send(chunk)
            except Exception:  # noqa: BLE001 - any send failure leaves the batch queued
                break
            for _ in chunk:
                self._items.popleft()
            sent += len(chunk)
        return sent


def _looks_like_command(payload: bytes) -> bool:
    try:
        data = json.loads(payload)
    except ValueError:
        return False
    if not isinstance(data, dict):
        return False
    if "action" in data and "params" in data:
        return True
    try:
        CommandEnvelope.model_validate(data)
    except ValidationError:
        return False
    return True
