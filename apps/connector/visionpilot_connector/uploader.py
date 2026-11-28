"""Frame uploader with an offline queue: frames are held through an outage, then sent in order."""

from __future__ import annotations

import logging
from typing import Protocol

from .cloud import CloudError, CloudRejected
from .frame_queue import FrameQueue, QueuedFrame

log = logging.getLogger(__name__)


class FrameSink(Protocol):
    async def upload_frame(
        self, source_id: str, jpeg: bytes, captured_at: float, motion: float = 0.0
    ) -> None: ...

    async def upload_clip(
        self, source_id: str, frames: list[bytes], captured_at: float
    ) -> None: ...


class QueuedUploader:
    """Implements the relay's ``Uploader``. Retriable failures queue the frame on disk.

    While frames are queued, new ones queue behind them so order is kept. A frame the cloud
    refuses outright (``CloudRejected``) is dropped: retrying cannot help and would block the
    queue. A queued frame is signed when it is finally sent, so its capture time on the cloud
    is the send time. That is acceptable for short outages and is documented in HARDWARE.md.
    """

    def __init__(self, cloud: FrameSink, queue: FrameQueue) -> None:
        self._cloud = cloud
        self._queue = queue
        self.sent = 0
        self.clips_sent = 0
        self.queued = 0
        self.rejected = 0

    async def upload_frame(
        self, source_id: str, jpeg: bytes, captured_at: float, motion: float = 0.0
    ) -> None:
        if len(self._queue) == 0:
            try:
                await self._cloud.upload_frame(source_id, jpeg, captured_at, motion)
            except CloudRejected as exc:
                self.rejected += 1
                log.warning("frame for %s refused: %s", source_id, exc)
                return
            except CloudError:
                pass
            else:
                self.sent += 1
                return
        self._queue.put(source_id, jpeg, motion)
        self.queued += 1

    async def upload_clip(self, source_id: str, frames: list[bytes], captured_at: float) -> None:
        """Send the clip. Clips are not queued offline (large); on any failure the newest frame
        goes through the normal frame path, which queues it, so the event is not lost."""
        if not frames:
            return
        if len(self._queue) == 0:
            try:
                await self._cloud.upload_clip(source_id, frames, captured_at)
            except CloudError as exc:
                log.info("clip for %s not uploaded, sending newest frame: %s", source_id, exc)
            else:
                self.clips_sent += 1
                return
        await self.upload_frame(source_id, frames[-1], captured_at)

    async def drain(self) -> int:
        async def send(frame: QueuedFrame) -> None:
            try:
                await self._cloud.upload_frame(frame.source_id, frame.jpeg, 0.0, frame.motion)
            except CloudRejected as exc:
                self.rejected += 1
                log.warning("queued frame for %s refused: %s", frame.source_id, exc)

        sent = await self._queue.drain(send)
        self.sent += sent
        return sent
