"""Serves clip requests from the ring buffers.

Runs as one consumer in the ``ingest-clip-workers`` group. A request can only be served
by the process that holds that camera's ring buffer, so a worker that receives a request
for a camera it does not own must hand it back rather than fail it — see ``_handle``.
"""

from __future__ import annotations

import asyncio
import logging
import tempfile
import uuid
from pathlib import Path

from visionpilot_core import (
    Bus,
    ClipReady,
    ClipRequest,
    ConsumerGroups,
    Streams,
)

from .config import settings
from .ring_buffer import RingBuffer, extract_clip
from .storage import Storage

log = logging.getLogger(__name__)


class ClipWorker:
    def __init__(self, bus: Bus, storage: Storage, owned_sources: set[str]) -> None:
        self.bus = bus
        self.storage = storage
        # Live reference to the supervisor's set, so newly adopted cameras are
        # immediately serviceable without restarting this worker.
        self.owned_sources = owned_sources
        self.consumer = f"clip-{uuid.uuid4().hex[:8]}"
        self._stop = asyncio.Event()

    async def run(self) -> None:
        await self.bus.ensure_group(Streams.CLIP_REQUESTS, ConsumerGroups.INGEST_CLIPS)
        log.info("clip worker started as %s", self.consumer)

        while not self._stop.is_set():
            try:
                messages = await self.bus.read_group(
                    Streams.CLIP_REQUESTS,
                    ConsumerGroups.INGEST_CLIPS,
                    self.consumer,
                    count=4,
                    block_ms=5000,
                )
                for message_id, fields in messages:
                    await self._process(message_id, fields)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.error("clip worker loop error: %s", exc)
                await asyncio.sleep(2)

    async def stop(self) -> None:
        self._stop.set()

    async def _process(self, message_id: str, fields: dict[str, str]) -> None:
        try:
            request = ClipRequest.model_validate(fields)
        except Exception as exc:  # noqa: BLE001
            # Malformed payload: log and ACK. Leaving it pending would have it
            # redelivered forever and block the group.
            log.error("dropping malformed clip request %s: %s", message_id, exc)
            await self.bus.ack(Streams.CLIP_REQUESTS, ConsumerGroups.INGEST_CLIPS, message_id)
            return

        if request.source_id not in self.owned_sources:
            # Another process holds this camera's buffer. Do NOT ack — leaving the
            # message pending lets the correct owner claim it via XAUTOCLAIM. Acking
            # here would silently discard a clip the user is waiting for.
            return

        await self.bus.ack(Streams.CLIP_REQUESTS, ConsumerGroups.INGEST_CLIPS, message_id)
        # Detached: extraction waits out the post-roll, and blocking the read loop for
        # that long would stall every other clip request.
        asyncio.create_task(self._handle(request))

    async def _handle(self, request: ClipRequest) -> None:
        ring = RingBuffer(
            settings.RING_BUFFER_DIR,
            request.source_id,
            settings.RING_BUFFER_SECONDS,
            settings.SEGMENT_SECONDS,
        )

        # The post-roll has not been recorded yet at the moment the event fires, so wait
        # for it — plus one segment, since the segment covering the end must be closed
        # before it is readable.
        wait_seconds = request.post_seconds + settings.SEGMENT_SECONDS + 1
        await asyncio.sleep(wait_seconds)

        output_dir = Path(tempfile.gettempdir()) / "visionpilot" / "clips"
        output_dir.mkdir(parents=True, exist_ok=True)
        output_path = output_dir / f"{request.event_id}.mp4"

        result = await extract_clip(
            ring=ring,
            center_ms=request.center_ms,
            pre_seconds=request.pre_seconds,
            post_seconds=request.post_seconds,
            output_path=output_path,
            ffmpeg=settings.FFMPEG_BINARY,
        )

        if not result.ok or result.path is None:
            log.warning("clip extraction failed for event %s: %s", request.event_id, result.error)
            await self.bus.publish(
                Streams.CLIPS_READY,
                ClipReady(
                    event_id=request.event_id,
                    ok=False,
                    storage_key=None,
                    duration_ms=None,
                    size_bytes=None,
                    error=result.error,
                ),
            )
            return

        try:
            await self.storage.put_file(request.storage_key, str(result.path), "video/mp4")
            await self.bus.publish(
                Streams.CLIPS_READY,
                ClipReady(
                    event_id=request.event_id,
                    ok=True,
                    storage_key=request.storage_key,
                    duration_ms=result.duration_ms,
                    size_bytes=result.bytes,
                ),
            )
            log.info(
                "clip ready for event %s (%.1fs, %d bytes)",
                request.event_id,
                (result.duration_ms or 0) / 1000,
                result.bytes or 0,
            )
        except Exception as exc:  # noqa: BLE001
            log.error("clip upload failed for event %s: %s", request.event_id, exc)
            await self.bus.publish(
                Streams.CLIPS_READY,
                ClipReady(
                    event_id=request.event_id,
                    ok=False,
                    storage_key=None,
                    duration_ms=None,
                    size_bytes=None,
                    error=f"Upload failed: {exc}",
                ),
            )
        finally:
            result.path.unlink(missing_ok=True)
