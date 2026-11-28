"""Agent loop: heartbeat, learn the assigned cameras, relay them, flush queued state.

Only outbound connections are made. Cloud failures never stop the local side: the bridges keep
queueing state and the relay keeps its last known assignment.
"""

from __future__ import annotations

import asyncio
import logging

from visionpilot_core import connector as proto

from .cloud import CloudApi, CloudError
from .state_queue import StateQueue

log = logging.getLogger(__name__)


class Agent:
    def __init__(
        self, cloud: CloudApi, queue: StateQueue, capabilities: list[proto.Capability]
    ) -> None:
        self._cloud = cloud
        self._queue = queue
        self._capabilities = capabilities
        self.sources: list[proto.AssignedSource] = []
        self.online = False
        self.interval_s = proto.HEARTBEAT_INTERVAL_SECONDS

    async def tick(self) -> None:
        try:
            reply = await self._cloud.heartbeat(
                queue_depth=len(self._queue), capabilities=self._capabilities
            )
        except CloudError as exc:
            self.online = False
            log.warning("cloud unreachable or refused: %s", exc)
            return
        self.online = True
        self.sources = reply.sources
        self.interval_s = reply.interval_s

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            await self.tick()
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.interval_s)
            except TimeoutError:
                pass
