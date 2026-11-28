"""Sliding-window rate limiter.

Two backends behind one interface. ``MemoryBackend`` is per-process and is what tests and
single-replica development use. ``RedisBackend`` keeps one sorted set per key so limits hold
across API replicas.

Failure policy (docs/SECURITY.md): when Redis is unreachable, auth routes fail closed (deny) and
everything else fails open (allow), so a Redis outage cannot lock every user out of reads but
also cannot become a window for credential stuffing.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Protocol

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Decision:
    allowed: bool
    retry_after: int = 0


class Backend(Protocol):
    async def hit(self, key: str, limit: int, window: float) -> Decision: ...


class MemoryBackend:
    """Exact sliding window using a deque of timestamps per key."""

    def __init__(self, max_keys: int = 100_000) -> None:
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._max_keys = max_keys

    async def hit(self, key: str, limit: int, window: float) -> Decision:
        now = time.monotonic()
        if len(self._hits) > self._max_keys:
            self._evict(now, window)
        bucket = self._hits[key]
        while bucket and now - bucket[0] >= window:
            bucket.popleft()
        if len(bucket) >= limit:
            retry = int(window - (now - bucket[0])) + 1
            return Decision(False, max(retry, 1))
        bucket.append(now)
        return Decision(True)

    def _evict(self, now: float, window: float) -> None:
        # Bound memory under a spray of unique keys: drop keys whose window has fully expired.
        for key in [k for k, b in self._hits.items() if not b or now - b[-1] >= window]:
            del self._hits[key]


class RedisBackend:
    """Sorted-set sliding window. ``client`` is a ``redis.asyncio.Redis``."""

    def __init__(self, client) -> None:  # noqa: ANN001
        self._client = client

    async def hit(self, key: str, limit: int, window: float) -> Decision:
        now = time.time()
        rkey = f"rl:{key}"
        pipe = self._client.pipeline()
        pipe.zremrangebyscore(rkey, 0, now - window)
        pipe.zcard(rkey)
        _, count = await pipe.execute()
        if count >= limit:
            oldest = await self._client.zrange(rkey, 0, 0, withscores=True)
            retry = int(window - (now - oldest[0][1])) + 1 if oldest else int(window)
            return Decision(False, max(retry, 1))
        pipe = self._client.pipeline()
        pipe.zadd(rkey, {f"{now}:{uuid.uuid4().hex[:8]}": now})
        pipe.expire(rkey, int(window) + 1)
        await pipe.execute()
        return Decision(True)


class RateLimiter:
    def __init__(self, backend: Backend | None = None) -> None:
        self.backend: Backend = backend or MemoryBackend()

    async def check(
        self,
        key: str,
        limit: int,
        window: float,
        *,
        fail_closed: bool = False,
    ) -> Decision:
        try:
            return await self.backend.hit(key, limit, window)
        except Exception as exc:  # noqa: BLE001
            # Alertable: the limiter is degraded.
            log.error(
                "rate limiter backend error (fail_%s): %s", "closed" if fail_closed else "open", exc
            )
            return Decision(False, 1) if fail_closed else Decision(True)
