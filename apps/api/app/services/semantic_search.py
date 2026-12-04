"""Semantic search over event descriptions (P6-04).

Indexing. A sweep embeds events that have no embedding yet, newest first, in bounded batches per
organisation, only for organisations with ``feature.semantic_search`` on. Each batch is checked
against the ``embeddings`` quota and metered in ``usage_meter``. The text embedded is the event
summary and camera name reduced to one printable line.

Searching. The query is embedded, then cosine similarity is computed in Python against at most
``MAX_SCAN`` of the organisation's most recent embeddings. ``org_id`` is part of every query.
Results sort by ``(score desc, id desc)`` and the cursor carries both values, so a page boundary
falls between two rows even when scores tie, and paging neither repeats nor skips a row.

Storage. ``event_embeddings.vector`` is JSON. On PostgreSQL the migration also adds a pgvector
``vec`` column. ``write_pgvector`` keeps it in step best effort; search does not read it yet.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from visionpilot_core.embeddings import (
    EmbeddingProvider,
    build_provider,
    cosine,
    prepare_text,
    text_tokens,
)

from ..config import get_settings
from ..models import CameraSource, Event, EventEmbedding
from ..pagination import clamp_limit, decode_cursor, encode_cursor, filter_hash
from . import ai_controls
from .metering import EMBEDDINGS, Meter
from .quotas import QuotaService

log = logging.getLogger(__name__)

FLAG = "feature.semantic_search"

INDEX_BATCH = 100
MAX_SCAN = 5000
MIN_SCORE = 0.1
MAX_QUERY_CHARS = 200
#: Query embeddings per organisation per hour. Enforced by the router with the rate limiter.
QUERIES_PER_HOUR = 120


class SearchError(ValueError):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def get_provider() -> EmbeddingProvider:
    return build_provider(get_settings().EMBEDDING_PROVIDER)


def event_text(summary: str, camera_name: str) -> str:
    return prepare_text(f"{camera_name}: {summary}")


async def write_pgvector(session: AsyncSession, embedding_id: str, vector: list[float]) -> None:
    """Copy a vector into the pgvector column. No-op elsewhere. Failure never blocks indexing."""
    if (await session.connection()).dialect.name != "postgresql":
        return
    literal = "[" + ",".join(f"{v:.6f}" for v in vector) + "]"
    try:
        async with session.begin_nested():
            await session.execute(
                sa.text("UPDATE event_embeddings SET vec = CAST(:v AS vector) WHERE id = :id"),
                {"v": literal, "id": embedding_id},
            )
    except Exception as exc:  # noqa: BLE001
        log.warning("pgvector write skipped: %s", exc)


async def index_org(
    session: AsyncSession,
    org_id: str,
    provider: EmbeddingProvider,
    *,
    meter: Meter | None = None,
    quotas: QuotaService | None = None,
    batch: int = INDEX_BATCH,
) -> int:
    """Embed up to ``batch`` unindexed events of one organisation. Returns how many."""
    rows = (
        await session.execute(
            sa.select(Event.id, Event.source_id, Event.summary, CameraSource.name)
            .join(CameraSource, CameraSource.id == Event.source_id)
            .outerjoin(EventEmbedding, EventEmbedding.event_id == Event.id)
            .where(Event.org_id == org_id, EventEmbedding.id.is_(None))
            .order_by(Event.detected_at.desc(), Event.id.desc())
            .limit(batch)
        )
    ).all()
    if not rows:
        return 0
    if await ai_controls.blocked_reason(session, org_id) is not None:
        return 0
    if quotas is not None:
        decision = await quotas.check(session, org_id, EMBEDDINGS, add=len(rows))
        if decision is not None and decision.state == "blocked":
            return 0
    texts = [event_text(r.summary, r.name) for r in rows]
    vectors = await provider.embed(texts)
    for row, vector in zip(rows, vectors, strict=True):
        record = EventEmbedding(
            org_id=org_id,
            event_id=row.id,
            source_id=row.source_id,
            provider=provider.name,
            model=provider.model,
            dim=provider.dim,
            vector=vector,
        )
        session.add(record)
        await session.flush()
        await write_pgvector(session, record.id, vector)
    if meter is not None:
        await meter.incr(org_id, EMBEDDINGS, len(rows))
    return len(rows)


@dataclass(slots=True)
class Hit:
    event_id: str
    source_id: str
    score: float
    summary: str
    detected_at: Any
    embedding_id: str


async def search(
    session: AsyncSession,
    org_id: str,
    query: str,
    provider: EmbeddingProvider,
    *,
    source_id: str | None = None,
    limit: int | None = None,
    cursor: str | None = None,
    min_score: float = MIN_SCORE,
) -> tuple[list[Hit], str | None, int]:
    """One page of hits. Returns ``(hits, next_cursor, query_tokens)``."""
    text = prepare_text(query)[:MAX_QUERY_CHARS]
    if not text:
        raise SearchError(400, "Enter something to search for")
    size = clamp_limit(limit)
    fhash = filter_hash(q=text, source=source_id, min=round(min_score, 4), model=provider.model)
    anchor = decode_cursor(cursor, fhash) if cursor else None

    (query_vector,) = await provider.embed([text])
    stmt = (
        sa.select(
            EventEmbedding.id,
            EventEmbedding.event_id,
            EventEmbedding.source_id,
            EventEmbedding.vector,
            Event.summary,
            Event.detected_at,
        )
        .join(Event, Event.id == EventEmbedding.event_id)
        .where(
            EventEmbedding.org_id == org_id,
            Event.org_id == org_id,
            EventEmbedding.model == provider.model,
        )
        .order_by(EventEmbedding.created_at.desc(), EventEmbedding.id.desc())
        .limit(MAX_SCAN)
    )
    if source_id is not None:
        stmt = stmt.where(EventEmbedding.source_id == source_id)
    scored: list[Hit] = []
    for row in (await session.execute(stmt)).all():
        score = round(cosine(query_vector, list(row.vector)), 6)
        if score < min_score:
            continue
        scored.append(Hit(row.event_id, row.source_id, score, row.summary, row.detected_at, row.id))
    # Two stable sorts: id descending first, then score descending.
    scored.sort(key=lambda h: h.embedding_id, reverse=True)
    scored.sort(key=lambda h: h.score, reverse=True)
    if anchor is not None:
        scored = [h for h in scored if _after(h, float(anchor[0]), str(anchor[1]))]
    page = scored[:size]
    next_cursor = None
    if len(scored) > size and page:
        last = page[-1]
        next_cursor = encode_cursor(last.score, last.embedding_id, fhash)
    return page, next_cursor, text_tokens([text])


def _after(hit: Hit, score: float, row_id: str) -> bool:
    """True when ``hit`` sorts strictly after the anchor in (score desc, id desc) order."""
    if hit.score < score:
        return True
    return hit.score == score and hit.embedding_id < row_id


async def purge_org(session: AsyncSession, org_id: str) -> int:
    result = await session.execute(
        sa.delete(EventEmbedding)
        .where(EventEmbedding.org_id == org_id)
        .execution_options(synchronize_session=False)
    )
    return int(getattr(result, "rowcount", 0) or 0)


async def prune_orphans(session: AsyncSession) -> int:
    """Delete embeddings whose event is gone (retention, deletion). SQLite skips the cascade."""
    result = await session.execute(
        sa.delete(EventEmbedding)
        .where(~sa.exists().where(Event.id == EventEmbedding.event_id))
        .execution_options(synchronize_session=False)
    )
    return int(getattr(result, "rowcount", 0) or 0)


async def stats(session: AsyncSession, org_id: str) -> int:
    return int(
        (
            await session.execute(
                sa.select(sa.func.count(EventEmbedding.id)).where(EventEmbedding.org_id == org_id)
            )
        ).scalar_one()
    )
