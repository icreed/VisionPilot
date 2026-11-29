"""Redis Streams helper.

One implementation shared by the API and both workers, so the stream conventions —
consumer groups, JSON under a single ``data`` field, poison-pill handling — exist once.
"""

from __future__ import annotations

import json
import logging
from typing import Any, TypeVar

import redis.asyncio as redis
from pydantic import BaseModel

from .telemetry import TRACE_FIELD, inject_trace_context

log = logging.getLogger(__name__)

TModel = TypeVar("TModel", bound=BaseModel)


class Bus:
    def __init__(self, url: str, *, decode_responses: bool = True) -> None:
        # Every payload is JSON text; binary media travels via S3 rather than Redis.
        self.client: redis.Redis = redis.from_url(url, decode_responses=decode_responses)

    async def close(self) -> None:
        await self.client.aclose()

    async def ping(self) -> bool:
        return bool(await self.client.ping())

    # ------------------------------------------------------------------ groups

    async def ensure_group(self, stream: str, group: str) -> None:
        """Create a consumer group, tolerating the already-exists case.

        ``mkstream`` so a consumer can start before its producer has ever published —
        otherwise the first service to boot crashes on a missing key.
        """
        try:
            await self.client.xgroup_create(stream, group, id="0", mkstream=True)
            log.info("created consumer group %s on %s", group, stream)
        except redis.ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    # ------------------------------------------------------------------ publish

    async def publish(self, stream: str, payload: BaseModel | dict[str, Any]) -> str:
        body = (
            payload.model_dump(mode="json", by_alias=True, exclude_none=True)
            if isinstance(payload, BaseModel)
            else payload
        )
        fields: dict[Any, Any] = {"data": json.dumps(body)}
        # Trace context rides in its own field so ``data`` stays exactly the contract payload.
        # Absent when tracing is off; consumers tolerate its absence.
        header = inject_trace_context()
        if header:
            fields[TRACE_FIELD] = header
        return await self.client.xadd(stream, fields)

    # ------------------------------------------------------------------ consume

    async def read_group(
        self,
        stream: str,
        group: str,
        consumer: str,
        *,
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

    async def length(self, stream: str) -> int:
        return int(await self.client.xlen(stream))

    # ------------------------------------------------------------------ decode

    @staticmethod
    def decode(model: type[TModel], fields: dict[str, str]) -> TModel:
        """Parse and validate one message.

        Raises on malformed input. Callers should catch, log, and **still ack** — leaving a
        bad payload unacked parks it in the pending list to be redelivered forever, so one
        poison message would wedge the whole consumer group.
        """
        raw = fields.get("data")
        if raw is None:
            raise ValueError('stream message missing "data" field')
        return model.model_validate_json(raw)
