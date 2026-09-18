"""Redis Streams helpers shared by the ingest tasks."""

from __future__ import annotations

import json
import logging
from typing import Any

import redis.asyncio as redis

log = logging.getLogger(__name__)


class Bus:
    """Thin wrapper over Redis, with the stream conventions baked in."""

    def __init__(self, url: str) -> None:
        # decode_responses so payloads arrive as str; every message we exchange is
        # JSON text, and binary media travels via S3 rather than through Redis.
        self.client: redis.Redis = redis.from_url(url, decode_responses=True)

    async def close(self) -> None:
        await self.client.aclose()

    async def ensure_group(self, stream: str, group: str) -> None:
        """Create a consumer group, tolerating the already-exists case.

        ``mkstream`` so a consumer can start before its producer has ever published —
        otherwise the first worker to boot crashes on a missing key.
        """
        try:
            await self.client.xgroup_create(stream, group, id="0", mkstream=True)
            log.info("created consumer group %s on %s", group, stream)
        except redis.ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    async def publish(self, stream: str, payload: Any) -> str:
        """Publish a Pydantic model or plain dict as a single JSON field."""
        if hasattr(payload, "model_dump"):
            body = payload.model_dump(mode="json", by_alias=True, exclude_none=True)
        else:
            body = payload
        return await self.client.xadd(stream, {"data": json.dumps(body)})

    async def read_group(
        self,
        stream: str,
        group: str,
        consumer: str,
        count: int = 16,
        block_ms: int = 5000,
    ) -> list[tuple[str, dict[str, str]]]:
        """Blocking batch read. Returns [] on timeout so callers can loop cleanly."""
        response = await self.client.xreadgroup(
            groupname=group,
            consumername=consumer,
            streams={stream: ">"},
            count=count,
            block=block_ms,
        )
        if not response:
            return []
        _stream_name, entries = response[0]
        return list(entries)

    async def ack(self, stream: str, group: str, message_id: str) -> None:
        await self.client.xack(stream, group, message_id)

    @staticmethod
    def decode(fields: dict[str, str]) -> Any:
        raw = fields.get("data")
        if raw is None:
            raise ValueError('stream message missing "data" field')
        return json.loads(raw)
