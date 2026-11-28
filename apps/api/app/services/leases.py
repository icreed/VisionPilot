"""Short leases shared between API replicas, plus a change counter.

:class:`RedisLease` is what runs in production. :class:`InMemoryLease` is the test double and
the single-process fallback. A lease has an owner token, so a replica whose lease expired cannot
release the next owner's lease.
"""

from __future__ import annotations

import secrets
import time
from typing import Any, Protocol

_RELEASE_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('del', KEYS[1])
end
return 0
"""

_RENEW_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('expire', KEYS[1], ARGV[2])
end
return 0
"""


class Lease(Protocol):
    async def acquire(self, name: str, ttl_seconds: int) -> str | None:
        """Return an owner token, or None while another holder has the lease."""
        ...

    async def release(self, name: str, token: str) -> None: ...

    async def renew(self, name: str, token: str, ttl_seconds: int) -> bool:
        """Extend the lease while ``token`` still owns it. False once it was lost."""
        ...

    async def bump(self, name: str) -> None:
        """Record that something changed, so the lease holder knows to run again."""
        ...

    async def generation(self, name: str) -> int: ...


class InMemoryLease:
    def __init__(self) -> None:
        self._held: dict[str, tuple[str, float]] = {}
        self._gen: dict[str, int] = {}

    async def acquire(self, name: str, ttl_seconds: int) -> str | None:
        held = self._held.get(name)
        if held is not None and held[1] > time.monotonic():
            return None
        token = secrets.token_hex(8)
        self._held[name] = (token, time.monotonic() + ttl_seconds)
        return token

    async def release(self, name: str, token: str) -> None:
        held = self._held.get(name)
        if held is not None and held[0] == token:
            del self._held[name]

    async def renew(self, name: str, token: str, ttl_seconds: int) -> bool:
        held = self._held.get(name)
        if held is None or held[0] != token or held[1] <= time.monotonic():
            return False
        self._held[name] = (token, time.monotonic() + ttl_seconds)
        return True

    async def bump(self, name: str) -> None:
        self._gen[name] = self._gen.get(name, 0) + 1

    async def generation(self, name: str) -> int:
        return self._gen.get(name, 0)


class RedisLease:
    def __init__(self, client: Any, prefix: str = "vp:lease") -> None:
        self._client = client
        self._prefix = prefix

    async def acquire(self, name: str, ttl_seconds: int) -> str | None:
        token = secrets.token_hex(8)
        ok = await self._client.set(f"{self._prefix}:{name}", token, nx=True, ex=ttl_seconds)
        return token if ok else None

    async def release(self, name: str, token: str) -> None:
        await self._client.eval(_RELEASE_LUA, 1, f"{self._prefix}:{name}", token)

    async def renew(self, name: str, token: str, ttl_seconds: int) -> bool:
        result = await self._client.eval(
            _RENEW_LUA, 1, f"{self._prefix}:{name}", token, str(ttl_seconds)
        )
        return bool(result)

    async def bump(self, name: str) -> None:
        await self._client.incr(f"{self._prefix}:{name}:gen")

    async def generation(self, name: str) -> int:
        value = await self._client.get(f"{self._prefix}:{name}:gen")
        return int(value) if value else 0
