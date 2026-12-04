"""Semantic search over event descriptions (P6-04).

Behind ``feature.semantic_search`` (404 while off). Searching needs MEMBER; indexing on demand,
status and wiping the index need ADMIN. Every query is scoped to the caller's organisation.
Results use cursor pagination and return ``{items, nextCursor}``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from visionpilot_core.embeddings import ProviderNotConfigured
from visionpilot_core.schema import CamelModel

from ..deps import AdminDep, ClientIpDep, CurrentUserDep, SessionDep, require_flag, require_member
from ..pagination import Page
from ..services import ai_controls, audit
from ..services import semantic_search as ss
from ..services.metering import SEARCH_QUERIES

router = APIRouter(
    prefix="/search",
    tags=["semantic-search"],
    dependencies=[Depends(require_member), Depends(require_flag(ss.FLAG))],
)


class HitOut(CamelModel):
    event_id: str
    source_id: str
    score: float
    summary: str
    detected_at: datetime


class IndexStatus(CamelModel):
    indexed: int
    provider: str
    model: str


class IndexRun(CamelModel):
    indexed: int


class IndexWipe(CamelModel):
    deleted: int


def _provider():  # noqa: ANN202
    try:
        return ss.get_provider()
    except ProviderNotConfigured as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from None


@router.get("/events", response_model=Page[HitOut])
async def search_events(
    request: Request,
    session: SessionDep,
    user: CurrentUserDep,
    q: Annotated[str, Query(min_length=1, max_length=500)],
    source_id: Annotated[str | None, Query(alias="sourceId")] = None,
    min_score: Annotated[float, Query(alias="minScore", ge=0, le=1)] = ss.MIN_SCORE,
    limit: Annotated[int | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[HitOut]:
    org_id = user.org_id
    await ai_controls.ensure_allowed(session, org_id)
    decision = await request.app.state.rate_limiter.check(
        f"search:{org_id}", ss.QUERIES_PER_HOUR, 3600.0, fail_closed=True
    )
    if not decision.allowed:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many searches. Try later.")
    quotas = getattr(request.app.state, "quotas", None)
    if quotas is not None and not cursor:
        await quotas.enforce(session, org_id, SEARCH_QUERIES, add=1)
    try:
        hits, next_cursor, _ = await ss.search(
            session,
            org_id,
            q,
            _provider(),
            source_id=source_id,
            limit=limit,
            cursor=cursor,
            min_score=min_score,
        )
    except ss.SearchError as exc:
        raise HTTPException(exc.status, exc.detail) from None
    accounting = getattr(request.app.state, "accounting", None)
    if accounting is not None and not cursor:
        await accounting.meter.incr(org_id, SEARCH_QUERIES, 1)
    return Page[HitOut](
        items=[
            HitOut(
                event_id=h.event_id,
                source_id=h.source_id,
                score=h.score,
                summary=h.summary,
                detected_at=h.detected_at,
            )
            for h in hits
        ],
        next_cursor=next_cursor,
    )


@router.get("/index", response_model=IndexStatus)
async def index_status(session: SessionDep, user: AdminDep) -> IndexStatus:
    provider = _provider()
    return IndexStatus(
        indexed=await ss.stats(session, user.org_id), provider=provider.name, model=provider.model
    )


@router.post("/index", response_model=IndexRun)
async def run_index(
    request: Request, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> IndexRun:
    """Index one bounded batch now. The scheduled sweep does the same for every organisation."""
    accounting = getattr(request.app.state, "accounting", None)
    count = await ss.index_org(
        session,
        user.org_id,
        _provider(),
        meter=accounting.meter if accounting else None,
        quotas=accounting.quotas if accounting else None,
    )
    await audit.record(
        session,
        action="search_index.run",
        target_type="organization",
        target_id=user.org_id,
        org_id=user.org_id,
        actor_id=user.id,
        metadata={"indexed": count},
        ip=ip,
    )
    await session.commit()
    return IndexRun(indexed=count)


@router.delete("/index", response_model=IndexWipe)
async def wipe_index(session: SessionDep, user: AdminDep, ip: ClientIpDep) -> IndexWipe:
    deleted = await ss.purge_org(session, user.org_id)
    await audit.record(
        session,
        action="search_index.wiped",
        target_type="organization",
        target_id=user.org_id,
        org_id=user.org_id,
        actor_id=user.id,
        metadata={"deleted": deleted},
        ip=ip,
    )
    await session.commit()
    return IndexWipe(deleted=deleted)
