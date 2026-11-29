"""On-call schedules, shifts and pages. Behind ``feature.oncall`` (404 while off).

Members can read schedules, see who is on call and acknowledge a page they received. Admins create
and edit schedules and shifts and may page by hand. Every query carries ``org_id``; a user id in
a shift must belong to the same organisation.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import Field, field_validator
from visionpilot_core.enums import AlertSeverity, PageStatus, UserRole
from visionpilot_core.schema import CamelModel

from ..deps import AdminDep, ClientIpDep, CurrentUserDep, SessionDep, require_flag, require_member
from ..models import OnCallPage, OnCallSchedule, OnCallShift, User
from ..pagination import Page, paginate
from ..schemas import OkResponse
from ..services import audit, oncall
from ..services.notifications import safe_path

router = APIRouter(
    prefix="/oncall",
    tags=["oncall"],
    dependencies=[Depends(require_member), Depends(require_flag(oncall.FLAG))],
)

PAGE_LIMIT = (10, 60.0)
MAX_SCHEDULES = 50
MAX_SHIFT_DAYS = 366
MAX_TIER = 5


class ScheduleIn(CamelModel):
    name: Annotated[str, Field(min_length=1, max_length=120)]
    timezone: Annotated[str, Field(max_length=64)] = "UTC"
    escalate_after_seconds: Annotated[
        int, Field(ge=oncall.MIN_ESCALATE_SECONDS, le=oncall.MAX_ESCALATE_SECONDS)
    ] = 300
    enabled: bool = True

    @field_validator("timezone")
    @classmethod
    def _zone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("unknown time zone") from None
        return value


class SchedulePatch(CamelModel):
    name: Annotated[str | None, Field(min_length=1, max_length=120)] = None
    timezone: Annotated[str | None, Field(max_length=64)] = None
    escalate_after_seconds: Annotated[
        int | None, Field(ge=oncall.MIN_ESCALATE_SECONDS, le=oncall.MAX_ESCALATE_SECONDS)
    ] = None
    enabled: bool | None = None

    @field_validator("timezone")
    @classmethod
    def _zone(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                ZoneInfo(value)
            except (ZoneInfoNotFoundError, ValueError):
                raise ValueError("unknown time zone") from None
        return value


class ScheduleOut(CamelModel):
    id: str
    name: str
    timezone: str
    escalate_after_seconds: int
    enabled: bool
    created_at: datetime


class ShiftIn(CamelModel):
    user_id: Annotated[str, Field(min_length=1, max_length=32)]
    tier: Annotated[int, Field(ge=0, le=MAX_TIER)] = 0
    starts_at: datetime
    ends_at: datetime


class ShiftOut(CamelModel):
    id: str
    schedule_id: str
    user_id: str
    user_email: str | None = None
    tier: int
    starts_at: datetime
    ends_at: datetime


class OnCallUser(CamelModel):
    id: str
    email: str
    name: str | None


class CurrentOut(CamelModel):
    tier: int | None
    users: list[OnCallUser]


class PageIn(CamelModel):
    schedule_id: Annotated[str, Field(min_length=1, max_length=32)]
    severity: AlertSeverity = AlertSeverity.CRITICAL
    title: Annotated[str, Field(min_length=1, max_length=200)]
    body: Annotated[str, Field(min_length=1, max_length=500)]
    path: Annotated[str | None, Field(max_length=500)] = None


class PageOut(CamelModel):
    id: str
    schedule_id: str
    source_id: str | None
    severity: AlertSeverity
    title: str
    body: str
    url: str | None
    status: PageStatus
    tier: int
    notified_user_ids: list[str]
    next_escalation_at: datetime | None
    escalation_count: int
    acked_at: datetime | None
    acked_by_id: str | None
    created_at: datetime


def _not_found(what: str = "Not found") -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=what)


def _schedule_out(row: OnCallSchedule) -> ScheduleOut:
    return ScheduleOut(
        id=row.id,
        name=row.name,
        timezone=row.timezone,
        escalate_after_seconds=row.escalate_after_seconds,
        enabled=row.enabled,
        created_at=row.created_at,
    )


def _page_out(row: OnCallPage) -> PageOut:
    return PageOut(
        id=row.id,
        schedule_id=row.schedule_id,
        source_id=row.source_id,
        severity=row.severity,
        title=row.title,
        body=row.body,
        url=row.url,
        status=row.status,
        tier=row.tier,
        notified_user_ids=list(row.notified_user_ids or []),
        next_escalation_at=row.next_escalation_at,
        escalation_count=row.escalation_count,
        acked_at=row.acked_at,
        acked_by_id=row.acked_by_id,
        created_at=row.created_at,
    )


async def _owned_schedule(session: SessionDep, org_id: str, schedule_id: str) -> OnCallSchedule:
    row = (
        await session.execute(
            sa.select(OnCallSchedule).where(
                OnCallSchedule.id == schedule_id, OnCallSchedule.org_id == org_id
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise _not_found("Schedule not found")
    return row


# ---------------------------------------------------------------- people


@router.get("/people", response_model=Page[OnCallUser])
async def list_people(
    session: SessionDep,
    user: AdminDep,
    limit: Annotated[int | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[OnCallUser]:
    """Active members of the caller's organisation, for choosing who goes on a shift."""
    query = sa.select(User).where(User.org_id == user.org_id, User.is_active.is_(True))
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=User.created_at,
        id_col=User.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
    )
    return Page[OnCallUser](
        items=[OnCallUser(id=r[0].id, email=r[0].email, name=r[0].name) for r in rows],
        next_cursor=next_cursor,
    )


# ---------------------------------------------------------------- schedules


@router.get("/schedules", response_model=Page[ScheduleOut])
async def list_schedules(
    session: SessionDep,
    user: CurrentUserDep,
    limit: Annotated[int | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[ScheduleOut]:
    query = sa.select(OnCallSchedule).where(OnCallSchedule.org_id == user.org_id)
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=OnCallSchedule.created_at,
        id_col=OnCallSchedule.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
    )
    return Page[ScheduleOut](items=[_schedule_out(r[0]) for r in rows], next_cursor=next_cursor)


@router.post("/schedules", response_model=ScheduleOut, status_code=status.HTTP_201_CREATED)
async def create_schedule(
    body: ScheduleIn, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> ScheduleOut:
    count = (
        await session.execute(
            sa.select(sa.func.count(OnCallSchedule.id)).where(OnCallSchedule.org_id == user.org_id)
        )
    ).scalar_one()
    if count >= MAX_SCHEDULES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Schedule limit reached ({MAX_SCHEDULES})",
        )
    row = OnCallSchedule(
        org_id=user.org_id,
        name=body.name,
        timezone=body.timezone,
        escalate_after_seconds=body.escalate_after_seconds,
        enabled=body.enabled,
    )
    session.add(row)
    await session.flush()
    await audit.record(
        session,
        action="oncall.schedule_created",
        target_type="oncall_schedule",
        target_id=row.id,
        org_id=user.org_id,
        actor_id=user.id,
        metadata={"name": row.name},
        ip=ip,
    )
    await session.commit()
    return _schedule_out(row)


@router.patch("/schedules/{schedule_id}", response_model=ScheduleOut)
async def update_schedule(
    schedule_id: str, body: SchedulePatch, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> ScheduleOut:
    row = await _owned_schedule(session, user.org_id, schedule_id)
    for field in ("name", "timezone", "escalate_after_seconds", "enabled"):
        value = getattr(body, field)
        if value is not None:
            setattr(row, field, value)
    await audit.record(
        session,
        action="oncall.schedule_updated",
        target_type="oncall_schedule",
        target_id=row.id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
    )
    await session.commit()
    return _schedule_out(row)


@router.delete("/schedules/{schedule_id}", response_model=OkResponse)
async def delete_schedule(
    schedule_id: str, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> OkResponse:
    row = await _owned_schedule(session, user.org_id, schedule_id)
    await session.delete(row)
    await audit.record(
        session,
        action="oncall.schedule_deleted",
        target_type="oncall_schedule",
        target_id=schedule_id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
    )
    await session.commit()
    return OkResponse()


# ---------------------------------------------------------------- shifts


@router.get("/schedules/{schedule_id}/shifts", response_model=Page[ShiftOut])
async def list_shifts(
    schedule_id: str,
    session: SessionDep,
    user: CurrentUserDep,
    limit: Annotated[int | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[ShiftOut]:
    await _owned_schedule(session, user.org_id, schedule_id)
    query = (
        sa.select(OnCallShift, User.email)
        .join(User, User.id == OnCallShift.user_id)
        .where(OnCallShift.schedule_id == schedule_id, OnCallShift.org_id == user.org_id)
    )
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=OnCallShift.created_at,
        id_col=OnCallShift.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={"schedule": schedule_id},
    )
    return Page[ShiftOut](
        items=[
            ShiftOut(
                id=r[0].id,
                schedule_id=r[0].schedule_id,
                user_id=r[0].user_id,
                user_email=r[1],
                tier=r[0].tier,
                starts_at=r[0].starts_at,
                ends_at=r[0].ends_at,
            )
            for r in rows
        ],
        next_cursor=next_cursor,
    )


@router.post(
    "/schedules/{schedule_id}/shifts",
    response_model=ShiftOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_shift(
    schedule_id: str, body: ShiftIn, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> ShiftOut:
    await _owned_schedule(session, user.org_id, schedule_id)
    starts = oncall.aware(body.starts_at)
    ends = oncall.aware(body.ends_at)
    if ends <= starts:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Shift must end after it starts",
        )
    if ends - starts > timedelta(days=MAX_SHIFT_DAYS):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"A shift can be at most {MAX_SHIFT_DAYS} days long",
        )
    member = (
        await session.execute(
            sa.select(User.email).where(
                User.id == body.user_id, User.org_id == user.org_id, User.is_active.is_(True)
            )
        )
    ).scalar_one_or_none()
    if member is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="User not found in this organisation",
        )
    row = OnCallShift(
        schedule_id=schedule_id,
        org_id=user.org_id,
        user_id=body.user_id,
        tier=body.tier,
        starts_at=starts,
        ends_at=ends,
    )
    session.add(row)
    await session.flush()
    await audit.record(
        session,
        action="oncall.shift_created",
        target_type="oncall_shift",
        target_id=row.id,
        org_id=user.org_id,
        actor_id=user.id,
        metadata={"userId": body.user_id, "tier": body.tier},
        ip=ip,
    )
    await session.commit()
    return ShiftOut(
        id=row.id,
        schedule_id=schedule_id,
        user_id=row.user_id,
        user_email=member,
        tier=row.tier,
        starts_at=row.starts_at,
        ends_at=row.ends_at,
    )


@router.delete("/shifts/{shift_id}", response_model=OkResponse)
async def delete_shift(
    shift_id: str, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> OkResponse:
    row = (
        await session.execute(
            sa.select(OnCallShift).where(
                OnCallShift.id == shift_id, OnCallShift.org_id == user.org_id
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise _not_found("Shift not found")
    await session.delete(row)
    await audit.record(
        session,
        action="oncall.shift_deleted",
        target_type="oncall_shift",
        target_id=shift_id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
    )
    await session.commit()
    return OkResponse()


@router.get("/schedules/{schedule_id}/current", response_model=CurrentOut)
async def current(schedule_id: str, session: SessionDep, user: CurrentUserDep) -> CurrentOut:
    await _owned_schedule(session, user.org_id, schedule_id)
    found = await oncall.on_call_now(session, schedule_id, datetime.now(UTC))
    if found is None:
        return CurrentOut(tier=None, users=[])
    rows = (
        await session.execute(
            sa.select(User.id, User.email, User.name).where(
                User.id.in_(found[1]), User.org_id == user.org_id
            )
        )
    ).all()
    return CurrentOut(
        tier=found[0], users=[OnCallUser(id=r[0], email=r[1], name=r[2]) for r in rows]
    )


# ---------------------------------------------------------------- pages


@router.get("/pages", response_model=Page[PageOut])
async def list_pages(
    session: SessionDep,
    user: CurrentUserDep,
    status_filter: Annotated[PageStatus | None, Query(alias="status")] = None,
    limit: Annotated[int | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[PageOut]:
    query = sa.select(OnCallPage).where(OnCallPage.org_id == user.org_id)
    if status_filter is not None:
        query = query.where(OnCallPage.status == status_filter)
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=OnCallPage.created_at,
        id_col=OnCallPage.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={"status": status_filter.value if status_filter else None},
    )
    return Page[PageOut](items=[_page_out(r[0]) for r in rows], next_cursor=next_cursor)


@router.post("/pages", response_model=PageOut, status_code=status.HTTP_201_CREATED)
async def create_page(
    body: PageIn, request: Request, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> PageOut:
    """Page whoever is on call right now. Rate limited, since it can ring phones."""
    decision = await request.app.state.rate_limiter.check(
        f"oncall-page:{user.id}", *PAGE_LIMIT, fail_closed=False
    )
    if not decision.allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many requests",
            headers={"Retry-After": str(decision.retry_after)},
        )
    schedule = await _owned_schedule(session, user.org_id, body.schedule_id)
    if not schedule.enabled:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Schedule is disabled"
        )
    result = await oncall.create_page(
        session,
        request.app.state.dispatcher,
        schedule,
        severity=body.severity,
        title=body.title,
        body=body.body,
        path=safe_path(body.path),
    )
    await audit.record(
        session,
        action="oncall.page_created",
        target_type="oncall_page",
        target_id=result.page.id,
        org_id=user.org_id,
        actor_id=user.id,
        metadata={"severity": body.severity.value, "notified": result.notified},
        ip=ip,
    )
    await session.commit()
    return _page_out(result.page)


@router.post("/pages/{page_id}/ack", response_model=OkResponse)
async def acknowledge_page(page_id: str, session: SessionDep, user: CurrentUserDep) -> OkResponse:
    ok = await oncall.acknowledge(
        session,
        page_id,
        org_id=user.org_id,
        user_id=user.id,
        is_admin=user.can(UserRole.ADMIN),
    )
    if not ok:
        raise _not_found("Page not found or already acknowledged")
    await session.commit()
    return OkResponse()
