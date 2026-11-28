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

    async def add(self, key: str, ttl: float) -> None: ...

    async def count(self, key: str, window: float) -> tuple[int, float]: ...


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

    async def add(self, key: str, ttl: float) -> None:
        """Record one event kept for ``ttl`` seconds, without a limit check."""
        now = time.monotonic()
        if len(self._hits) > self._max_keys:
            self._evict(now, ttl)
        bucket = self._hits[key]
        while bucket and now - bucket[0] >= ttl:
            bucket.popleft()
        bucket.append(now)

    async def count(self, key: str, window: float) -> tuple[int, float]:
        """Events newer than ``window`` seconds and the age of the oldest of them."""
        now = time.monotonic()
        recent = [t for t in self._hits.get(key, ()) if now - t < window]
        return len(recent), (now - recent[0]) if recent else 0.0

    def _evict(self, now: float, window: float) -> None:
        # Bound memory under a spray of unique keys: drop keys whose window has fully expired.
        for key in [k for k, b in self._hits.items() if not b or now - b[-1] >= window]:
            del self._hits[key]


_SLIDING_WINDOW_LUA = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
redis.call('ZREMRANGEBYSCORE', key, 0, now - window)
if redis.call('ZCARD', key) >= limit then
  local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
  return {0, oldest[2]}
end
redis.call('ZADD', key, now, ARGV[4])
redis.call('EXPIRE', key, math.ceil(window) + 1)
return {1, '0'}
"""


class RedisBackend:
    """Sorted-set sliding window. ``client`` is a ``redis.asyncio.Redis``.

    Trim, count and add run as one Lua script so concurrent requests cannot overshoot the limit.
    """

    def __init__(self, client) -> None:  # noqa: ANN001
        self._client = client

    async def hit(self, key: str, limit: int, window: float) -> Decision:
        now = time.time()
        allowed, oldest = await self._client.eval(
            _SLIDING_WINDOW_LUA,
            1,
            f"rl:{key}",
            now,
            window,
            limit,
            f"{now}:{uuid.uuid4().hex[:8]}",
        )
        if int(allowed) == 1:
            return Decision(True)
        retry = int(window - (now - float(oldest))) + 1
        return Decision(False, max(retry, 1))

    async def add(self, key: str, ttl: float) -> None:
        now = time.time()
        redis_key = f"rl:{key}"
        pipe = self._client.pipeline()
        pipe.zremrangebyscore(redis_key, 0, now - ttl)
        pipe.zadd(redis_key, {f"{now}:{uuid.uuid4().hex[:8]}": now})
        pipe.expire(redis_key, int(ttl) + 1)
        await pipe.execute()

    async def count(self, key: str, window: float) -> tuple[int, float]:
        now = time.time()
        redis_key = f"rl:{key}"
        recent = await self._client.zrangebyscore(redis_key, now - window, "+inf", withscores=True)
        if not recent:
            return 0, 0.0
        return len(recent), now - float(recent[0][1])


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

    async def record(self, key: str, ttl: float) -> None:
        """Count one event (for example a failed login). Errors are logged, never raised."""
        try:
            await self.backend.add(key, ttl)
        except Exception as exc:  # noqa: BLE001
            log.error("rate limiter backend error while recording: %s", exc)

    async def blocked_for(
        self, key: str, tiers: list[tuple[int, float]], *, fail_closed: bool = True
    ) -> int:
        """Seconds to wait if any ``(limit, window)`` tier is exceeded for ``key``, else 0.

        Read only: asking does not count as an event. ``tiers`` are ordered so a longer window
        carries a higher limit, which gives progressive throttling: a few quick failures wait
        briefly, a sustained run waits longer.
        """
        wait = 0
        for limit, window in tiers:
            try:
                seen, oldest_age = await self.backend.count(key, window)
            except Exception as exc:  # noqa: BLE001
                log.error("rate limiter backend error (count): %s", exc)
                return 1 if fail_closed else 0
            if seen >= limit:
                wait = max(wait, int(window - oldest_age) + 1)
        return wait

    async def count(self, key: str, window: float) -> int:
        try:
            return (await self.backend.count(key, window))[0]
        except Exception as exc:  # noqa: BLE001
            log.error("rate limiter backend error (count): %s", exc)
            return 0
