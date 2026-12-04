"""Incidents and incident timelines (P6-07).

Behind ``feature.incidents`` (404 while off). Reading is open to any member of the organisation,
changing needs ADMIN. Lists return ``{items, nextCursor}``. A summary is a suggestion produced on
request, rate limited, counted against the ``incident_summaries`` quota and metered. It changes
nothing until a person accepts it, and it never triggers a notification or a dispatch.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import Field
from visionpilot_core.schema import CamelModel

from ..deps import AdminDep, ClientIpDep, CurrentUserDep, SessionDep, require_flag
from ..models import Incident
from ..pagination import Page, paginate
from ..services import ai_controls, audit
from ..services import incidents as inc
from ..services.metering import INCIDENT_SUMMARIES

router = APIRouter(
    prefix="/incidents",
    tags=["incidents"],
    dependencies=[Depends(require_flag(inc.FLAG))],
)

LimitQ = Annotated[int | None, Query(ge=1, le=200)]
CursorQ = Annotated[str | None, Query()]


class IncidentIn(CamelModel):
    title: Annotated[str, Field(min_length=1, max_length=300)]
    event_ids: Annotated[list[str], Field(default_factory=list, max_length=inc.MAX_EVENTS)]


class EventsIn(CamelModel):
    event_ids: Annotated[list[str], Field(min_length=1, max_length=inc.MAX_EVENTS)]


class DecisionIn(CamelModel):
    accept: bool


class IncidentOut(CamelModel):
    id: str
    title: str
    status: str
    event_count: int
    opened_at: datetime
    closed_at: datetime | None
    summary: str | None
    summary_status: str
    summary_provider: str | None
    summary_at: datetime | None
    #: Always true for a model written summary: it is a suggestion for a person to review.
    summary_is_suggestion: bool
    warnings: list[str] = Field(default_factory=list)
    created_by: str | None


class TimelineItemOut(CamelModel):
    id: str
    at: datetime
    kind: str
    title: str
    event_id: str | None
    detail: dict[str, Any]


async def _out(
    session: SessionDep, row: Incident, warnings: list[str] | None = None
) -> IncidentOut:
    return IncidentOut(
        id=row.id,
        title=row.title,
        status=row.status,
        event_count=await inc.event_count(session, row.org_id, row.id),
        opened_at=row.opened_at,
        closed_at=row.closed_at,
        summary=row.summary,
        summary_status=row.summary_status,
        summary_provider=row.summary_provider,
        summary_at=row.summary_at,
        summary_is_suggestion=row.summary_status != "accepted" and row.summary is not None,
        warnings=warnings or [],
        created_by=row.created_by,
    )


def _http(exc: inc.IncidentError) -> HTTPException:
    return HTTPException(exc.status, exc.detail)


@router.post("", response_model=IncidentOut, status_code=status.HTTP_201_CREATED)
async def create_incident(body: IncidentIn, session: SessionDep, user: AdminDep) -> IncidentOut:
    try:
        row = await inc.create_incident(session, user.org_id, user.id, body.title, body.event_ids)
    except inc.IncidentError as exc:
        await session.rollback()
        raise _http(exc) from None
    await session.commit()
    return await _out(session, row)


@router.get("", response_model=Page[IncidentOut])
async def list_incidents(
    session: SessionDep,
    user: CurrentUserDep,
    status_filter: Annotated[str | None, Query(alias="status")] = None,
    limit: LimitQ = None,
    cursor: CursorQ = None,
) -> Page[IncidentOut]:
    query = sa.select(Incident).where(Incident.org_id == user.org_id)
    if status_filter:
        query = query.where(Incident.status == status_filter)
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=Incident.opened_at,
        id_col=Incident.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].opened_at, r[0].id),
        filters={"org": user.org_id, "status": status_filter},
    )
    return Page[IncidentOut](
        items=[await _out(session, r[0]) for r in rows], next_cursor=next_cursor
    )


@router.get("/{incident_id}", response_model=IncidentOut)
async def get_incident(incident_id: str, session: SessionDep, user: CurrentUserDep) -> IncidentOut:
    try:
        return await _out(session, await inc.get_incident(session, user.org_id, incident_id))
    except inc.IncidentError as exc:
        raise _http(exc) from None


@router.get("/{incident_id}/timeline", response_model=Page[TimelineItemOut])
async def get_timeline(
    incident_id: str,
    session: SessionDep,
    user: CurrentUserDep,
    limit: LimitQ = None,
    cursor: CursorQ = None,
) -> Page[TimelineItemOut]:
    try:
        items, next_cursor = await inc.timeline(
            session, user.org_id, incident_id, limit=limit, cursor=cursor
        )
    except inc.IncidentError as exc:
        raise _http(exc) from None
    return Page[TimelineItemOut](
        items=[
            TimelineItemOut(
                id=i.id, at=i.at, kind=i.kind, title=i.title, event_id=i.event_id, detail=i.detail
            )
            for i in items
        ],
        next_cursor=next_cursor,
    )


@router.post("/{incident_id}/events", response_model=IncidentOut)
async def add_events(
    incident_id: str, body: EventsIn, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> IncidentOut:
    try:
        row = await inc.get_incident(session, user.org_id, incident_id)
        added = await inc.add_events(session, user.org_id, row, body.event_ids, user.id)
    except inc.IncidentError as exc:
        await session.rollback()
        raise _http(exc) from None
    await audit.record(
        session,
        action="incident.events_added",
        target_type="incident",
        target_id=row.id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
        metadata={"added": added},
    )
    await session.commit()
    return await _out(session, row)


@router.delete("/{incident_id}/events/{event_id}", response_model=IncidentOut)
async def remove_event(
    incident_id: str, event_id: str, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> IncidentOut:
    try:
        row = await inc.get_incident(session, user.org_id, incident_id)
        await inc.remove_event(session, user.org_id, row, event_id)
    except inc.IncidentError as exc:
        await session.rollback()
        raise _http(exc) from None
    await audit.record(
        session,
        action="incident.event_removed",
        target_type="incident",
        target_id=row.id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
    )
    await session.commit()
    return await _out(session, row)


async def _set_status(
    incident_id: str, new: str, session: SessionDep, user: AdminDep, ip: str | None
) -> IncidentOut:
    try:
        row = await inc.get_incident(session, user.org_id, incident_id)
    except inc.IncidentError as exc:
        raise _http(exc) from None
    row.status = new
    row.closed_at = datetime.now(UTC) if new == "closed" else None
    await audit.record(
        session,
        action=f"incident.{'closed' if new == 'closed' else 'reopened'}",
        target_type="incident",
        target_id=row.id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
    )
    await session.commit()
    return await _out(session, row)


@router.post("/{incident_id}/close", response_model=IncidentOut)
async def close_incident(
    incident_id: str, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> IncidentOut:
    return await _set_status(incident_id, "closed", session, user, ip)


@router.post("/{incident_id}/reopen", response_model=IncidentOut)
async def reopen_incident(
    incident_id: str, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> IncidentOut:
    return await _set_status(incident_id, "open", session, user, ip)


@router.delete("/{incident_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_incident(
    incident_id: str, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> Response:
    try:
        row = await inc.get_incident(session, user.org_id, incident_id)
    except inc.IncidentError as exc:
        raise _http(exc) from None
    await session.execute(
        sa.delete(inc.IncidentEvent).where(inc.IncidentEvent.incident_id == row.id)
    )
    await session.delete(row)
    await audit.record(
        session,
        action="incident.deleted",
        target_type="incident",
        target_id=incident_id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
    )
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{incident_id}/summary", response_model=IncidentOut)
async def suggest_summary(
    incident_id: str, request: Request, session: SessionDep, user: AdminDep
) -> IncidentOut:
    try:
        row = await inc.get_incident(session, user.org_id, incident_id)
    except inc.IncidentError as exc:
        raise _http(exc) from None
    await ai_controls.ensure_allowed(session, user.org_id)
    decision = await request.app.state.rate_limiter.check(
        f"incident-summary:{user.org_id}", inc.SUMMARIES_PER_HOUR, 3600.0, fail_closed=True
    )
    if not decision.allowed:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Too many summary requests. Try again later.",
            headers={"Retry-After": str(decision.retry_after or 60)},
        )
    quotas = getattr(request.app.state, "quotas", None)
    if quotas is not None:
        await quotas.enforce(session, user.org_id, INCIDENT_SUMMARIES, add=1)
    try:
        provider = inc.get_provider(getattr(request.app.state, "incident_summary_provider", None))
        result = await inc.generate_summary(session, user.org_id, user.id, row, provider)
    except inc.IncidentError as exc:
        await session.rollback()
        raise _http(exc) from None
    await session.commit()
    accounting = getattr(request.app.state, "accounting", None)
    if accounting is not None:
        await accounting.meter.incr(user.org_id, INCIDENT_SUMMARIES, 1)
    return await _out(session, row, result.warnings)


@router.post("/{incident_id}/summary/decision", response_model=IncidentOut)
async def decide_summary(
    incident_id: str, body: DecisionIn, session: SessionDep, user: AdminDep
) -> IncidentOut:
    try:
        row = await inc.get_incident(session, user.org_id, incident_id)
        await inc.decide_summary(session, user.org_id, user.id, row, body.accept)
    except inc.IncidentError as exc:
        await session.rollback()
        raise _http(exc) from None
    await session.commit()
    return await _out(session, row)
