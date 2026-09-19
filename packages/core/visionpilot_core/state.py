"""Cross-frame scratch space for presets.

Some rules need memory between frames — loitering has to know when it first saw someone.
That state is deliberately behind a narrow interface rather than held in worker memory: the
API has several replicas and any of them may evaluate the next frame, so an in-process dict
would reset a dwell timer at random.
"""

from __future__ import annotations

from typing import Protocol

import redis.asyncio as redis


class PresetState(Protocol):
    """Minimal key/value interface with TTL. Implemented by Redis in production."""

    async def get(self, key: str) -> str | None: ...

    async def set(self, key: str, value: str, ttl_seconds: int) -> None: ...

    async def delete(self, key: str) -> None: ...


class RedisPresetState:
    def __init__(self, client: redis.Redis) -> None:
        self._client = client

    async def get(self, key: str) -> str | None:
        value = await self._client.get(key)
        return value if value is None or isinstance(value, str) else value.decode()

    async def set(self, key: str, value: str, ttl_seconds: int) -> None:
        await self._client.set(key, value, ex=max(1, int(ttl_seconds)))

    async def delete(self, key: str) -> None:
        await self._client.delete(key)


class InMemoryPresetState:
    """For tests. No TTL enforcement — nothing under test runs long enough to need it."""

    def __init__(self) -> None:
        self._store: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self._store.get(key)

    async def set(self, key: str, value: str, ttl_seconds: int) -> None:
        self._store[key] = value

    async def delete(self, key: str) -> None:
        self._store.pop(key, None)
