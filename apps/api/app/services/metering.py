"""Usage metering: per-org monthly counters in ``usage_meter``.

Writes are batched. Callers add to a buffer (``Meter.incr``), and one flush per interval turns
the buffer into a handful of multi-row upserts, so 300k active orgs produce database load in
proportion to *distinct counters touched*, not to frames processed. The buffer is either the
API process (``memory``) or a Redis hash (``redis``) that every replica shares.

Cameras and storage bytes are gauges, overwritten from a periodic snapshot. The other metrics
are additive.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any, Protocol

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import CameraSource, Event, EventMedia, UsageMeter

log = logging.getLogger(__name__)

FLAG = "feature.metering"

CAMERAS = "cameras"
FRAMES = "frames"
VLM_CALLS = "vlm_calls"
ACTIONS = "actions"
STORAGE_BYTES = "storage_bytes"
FEWSHOT_TOKENS = "fewshot_tokens"
NL_DRAFTS = "nl_drafts"
EMBEDDINGS = "embeddings"
SEARCH_QUERIES = "search_queries"
EVAL_RUNS = "eval_runs"
INCIDENT_SUMMARIES = "incident_summaries"
ALARM_FORWARDS = "alarm_forwards"

METRICS = (
    CAMERAS,
    FRAMES,
    VLM_CALLS,
    ACTIONS,
    STORAGE_BYTES,
    FEWSHOT_TOKENS,
    NL_DRAFTS,
    EMBEDDINGS,
    SEARCH_QUERIES,
    EVAL_RUNS,
    INCIDENT_SUMMARIES,
    ALARM_FORWARDS,
)
GAUGES = frozenset({CAMERAS, STORAGE_BYTES})

#: (period, org_id, metric, dimension)
Key = tuple[str, str, str, str]

UPSERT_CHUNK = 500
REDIS_HASH = "vp:meter:pending"
_SEP = "|"


def period_of(now: datetime | None = None) -> str:
    """Billing period as ``YYYYMM`` in UTC. Sorts correctly as a string and partitions by range."""
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    return f"{moment:%Y%m}"


def partition_statements(year: int, month: int, months: int) -> list[str]:
    """``CREATE TABLE IF NOT EXISTS ... PARTITION OF`` statements for ``months`` months from
    ``year``/``month``. Postgres only; not run by the test suite."""
    out = []
    index = year * 12 + (month - 1)
    for offset in range(months):
        y, m = divmod(index + offset, 12)
        ny, nm = divmod(index + offset + 1, 12)
        start, end = f"{y}{m + 1:02d}", f"{ny}{nm + 1:02d}"
        out.append(
            f"CREATE TABLE IF NOT EXISTS usage_meter_{start} PARTITION OF usage_meter "
            f"FOR VALUES FROM ('{start}') TO ('{end}')"
        )
    return out


def safe_partition_statements(year: int, month: int, months: int) -> list[str]:
    """Like ``partition_statements`` but safe when ``usage_meter_default`` already holds rows
    for a month being created (Postgres refuses to attach a partition that overlaps them).

    Run all statements in one transaction. The default partition is locked against writers
    first, then for each month: copy its rows to a temp table, delete them from the default
    partition, create the partition, and insert the rows back (they route to the new
    partition). Nothing is visible half done, and a failure rolls everything back. Postgres only.
    """
    out = ["LOCK TABLE usage_meter_default IN EXCLUSIVE MODE"]
    index = year * 12 + (month - 1)
    for offset in range(months):
        y, m = divmod(index + offset, 12)
        ny, nm = divmod(index + offset + 1, 12)
        start, end = f"{y}{m + 1:02d}", f"{ny}{nm + 1:02d}"
        window = f"period >= '{start}' AND period < '{end}'"
        temp = f"usage_meter_move_{start}"
        out += [
            f"CREATE TEMP TABLE {temp} ON COMMIT DROP AS "
            f"SELECT * FROM usage_meter_default WHERE {window}",
            f"DELETE FROM usage_meter_default WHERE {window}",
            f"CREATE TABLE IF NOT EXISTS usage_meter_{start} PARTITION OF usage_meter "
            f"FOR VALUES FROM ('{start}') TO ('{end}')",
            f"INSERT INTO usage_meter SELECT * FROM {temp}",
        ]
    return out


class CounterBuffer(Protocol):
    async def add(self, key: Key, amount: int) -> None: ...

    async def drain(self) -> dict[Key, int]: ...

    def pending(self, org_id: str, metric: str) -> int: ...


class MemoryBuffer:
    def __init__(self) -> None:
        self._counts: dict[Key, int] = {}

    async def add(self, key: Key, amount: int) -> None:
        self._counts[key] = self._counts.get(key, 0) + amount

    async def drain(self) -> dict[Key, int]:
        drained, self._counts = self._counts, {}
        return drained

    def pending(self, org_id: str, metric: str) -> int:
        return sum(v for (_, o, m, _d), v in self._counts.items() if o == org_id and m == metric)

    def __len__(self) -> int:
        return len(self._counts)


class RedisBuffer:
    """Shared buffer: ``HINCRBY`` to add, ``RENAME`` then read to drain.

    RENAME is atomic, so increments that arrive during a flush go to a fresh hash and none is
    lost or counted twice. ``pending`` is always 0 because other replicas' counts are not
    visible without a round trip; quotas tolerate that by design (a limit can be overshot by
    one flush interval of traffic).
    """

    def __init__(self, client: Any, hash_key: str = REDIS_HASH) -> None:
        self.client = client
        self.hash_key = hash_key

    async def add(self, key: Key, amount: int) -> None:
        await self.client.hincrby(self.hash_key, _SEP.join(key), amount)

    async def drain(self) -> dict[Key, int]:
        tmp = f"{self.hash_key}:draining"
        try:
            await self.client.rename(self.hash_key, tmp)
        except Exception as exc:  # noqa: BLE001
            if "no such key" in str(exc).lower():
                return {}
            raise
        raw = await self.client.hgetall(tmp)
        await self.client.delete(tmp)
        out: dict[Key, int] = {}
        for field, value in raw.items():
            name = field.decode() if isinstance(field, bytes) else field
            parts = name.split(_SEP)
            if len(parts) == 4:
                out[(parts[0], parts[1], parts[2], parts[3])] = int(value)
        return out

    def pending(self, org_id: str, metric: str) -> int:
        return 0


class Meter:
    """Buffers increments and writes them in batches."""

    def __init__(self, buffer: CounterBuffer | None = None) -> None:
        self.buffer: CounterBuffer = buffer or MemoryBuffer()

    async def incr(
        self,
        org_id: str,
        metric: str,
        amount: int = 1,
        dimension: str = "",
        now: datetime | None = None,
    ) -> None:
        if metric not in METRICS or metric in GAUGES:
            raise ValueError(f"{metric!r} is not an additive metric")
        if amount <= 0:
            return
        await self.buffer.add((period_of(now), org_id, metric, dimension), amount)

    def pending(self, org_id: str, metric: str) -> int:
        return self.buffer.pending(org_id, metric)

    async def flush(self, session: AsyncSession) -> dict[Key, int]:
        """Write everything buffered. On failure the counts go back, so nothing is lost."""
        drained = await self.buffer.drain()
        if not drained:
            return {}
        try:
            await upsert_usage(session, drained, additive=True)
            await session.commit()
        except Exception:
            await session.rollback()
            for key, amount in drained.items():
                await self.buffer.add(key, amount)
            raise
        return drained


async def upsert_usage(session: AsyncSession, counts: dict[Key, int], *, additive: bool) -> None:
    """Multi-row upsert. Additive adds to the stored value; otherwise the value is replaced."""
    if not counts:
        return
    dialect = session.get_bind().dialect.name
    from sqlalchemy.dialects import postgresql, sqlite

    insert: Any = postgresql.insert if dialect == "postgresql" else sqlite.insert

    now = datetime.now(UTC)
    items = list(counts.items())
    for start in range(0, len(items), UPSERT_CHUNK):
        rows = [
            {
                "period": p,
                "org_id": o,
                "metric": m,
                "dimension": d,
                "value": v,
                "updated_at": now,
            }
            for (p, o, m, d), v in items[start : start + UPSERT_CHUNK]
        ]
        stmt = insert(UsageMeter).values(rows)
        new = stmt.excluded.value
        stmt = stmt.on_conflict_do_update(
            index_elements=["period", "org_id", "metric", "dimension"],
            set_={
                "value": UsageMeter.value + new if additive else new,
                "updated_at": now,
            },
        )
        await session.execute(stmt)


async def usage_totals(session: AsyncSession, org_id: str, period: str) -> dict[str, int]:
    """Metric to value for one org and period, dimensions summed. One primary-key range read."""
    rows = (
        await session.execute(
            sa.select(UsageMeter.metric, sa.func.sum(UsageMeter.value))
            .where(UsageMeter.period == period, UsageMeter.org_id == org_id)
            .group_by(UsageMeter.metric)
        )
    ).all()
    return {metric: int(total or 0) for metric, total in rows}


async def usage_by_dimension(
    session: AsyncSession, org_id: str, period: str, metric: str
) -> dict[str, int]:
    rows = (
        await session.execute(
            sa.select(UsageMeter.dimension, UsageMeter.value).where(
                UsageMeter.period == period,
                UsageMeter.org_id == org_id,
                UsageMeter.metric == metric,
            )
        )
    ).all()
    return {dimension: int(value) for dimension, value in rows}


async def live_cameras(session: AsyncSession, org_id: str) -> int:
    return int(
        (
            await session.execute(
                sa.select(sa.func.count(CameraSource.id)).where(CameraSource.org_id == org_id)
            )
        ).scalar_one()
    )


async def snapshot_gauges(session: AsyncSession, now: datetime | None = None) -> int:
    """Overwrite the camera and storage gauges for the current period from live tables.

    Two grouped scans, run every few minutes by a sweep rather than per request. Returns the
    number of counters written.
    """
    period = period_of(now)
    counts: dict[Key, int] = {}
    cameras = (
        await session.execute(
            sa.select(CameraSource.org_id, sa.func.count(CameraSource.id)).group_by(
                CameraSource.org_id
            )
        )
    ).all()
    for org_id, count in cameras:
        counts[(period, org_id, CAMERAS, "")] = int(count)
    storage = (
        await session.execute(
            sa.select(Event.org_id, sa.func.coalesce(sa.func.sum(EventMedia.size_bytes), 0))
            .join(EventMedia, EventMedia.event_id == Event.id)
            .group_by(Event.org_id)
        )
    ).all()
    for org_id, total in storage:
        counts[(period, org_id, STORAGE_BYTES, "")] = int(total or 0)
    await upsert_usage(session, counts, additive=False)
    await session.commit()
    return len(counts)


def merge_keys(keys: Iterable[Key]) -> set[str]:
    """Org ids touched by a flush."""
    return {o for (_p, o, _m, _d) in keys}
