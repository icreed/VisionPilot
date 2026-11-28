"""On-call schedules, pages and escalation.

A schedule holds shifts. Each shift puts one user on call for a time range at a tier: tier 0 is
paged first, tier 1 is next, and so on. Several users may share a tier. A page notifies the
lowest tier that has someone on call right now and sets ``next_escalation_at``. If nobody
acknowledges before then, the sweep moves it to the next tier that has someone on call. When no
tier is left the page is EXHAUSTED and the organisation's owners and admins are notified once as
the last resort.

The escalation sweep claims each page with a conditional UPDATE on the tier it read, so two
replicas cannot both escalate the same page. It reads ``ix_oncall_pages_due`` in batches.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from visionpilot_core.enums import AlertSeverity, PageStatus

from ..db import rowcount
from ..models import OnCallPage, OnCallSchedule, OnCallShift, User
from . import audit
from .notifications import AlertMessage, Dispatcher

log = logging.getLogger(__name__)

FLAG = "feature.oncall"
ESCALATION_BATCH = 100
MIN_ESCALATE_SECONDS = 30
MAX_ESCALATE_SECONDS = 86_400


def aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


async def on_call_now(
    session: AsyncSession, schedule_id: str, at: datetime, *, min_tier: int = 0
) -> tuple[int, list[str]] | None:
    """The lowest tier at or above ``min_tier`` with someone on call, and its user ids."""
    rows = (
        await session.execute(
            sa.select(OnCallShift.tier, OnCallShift.user_id)
            .where(
                OnCallShift.schedule_id == schedule_id,
                OnCallShift.starts_at <= at,
                OnCallShift.ends_at > at,
                OnCallShift.tier >= min_tier,
            )
            .order_by(OnCallShift.tier.asc(), OnCallShift.user_id.asc())
            .limit(200)
        )
    ).all()
    if not rows:
        return None
    tier = rows[0][0]
    return tier, list(dict.fromkeys(user for t, user in rows if t == tier))


async def default_schedule(session: AsyncSession, org_id: str) -> OnCallSchedule | None:
    """The oldest enabled schedule. System alerts use it when no schedule is named."""
    return (
        await session.execute(
            sa.select(OnCallSchedule)
            .where(OnCallSchedule.org_id == org_id, OnCallSchedule.enabled.is_(True))
            .order_by(OnCallSchedule.created_at.asc(), OnCallSchedule.id.asc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def _notify(
    session: AsyncSession,
    dispatcher: Dispatcher,
    user_ids: list[str],
    message: AlertMessage,
    now: datetime,
) -> int:
    users = (
        (
            await session.execute(
                sa.select(User).where(
                    User.id.in_(user_ids), User.is_active.is_(True), User.is_suspended.is_(False)
                )
            )
        )
        .scalars()
        .all()
    )
    count = 0
    for user in users:
        results = await dispatcher.notify_user(session, user, message, now)
        count += sum(1 for r in results if r.outcome in ("SENT", "HELD"))
    return count


@dataclass(frozen=True, slots=True)
class PageResult:
    page: OnCallPage
    notified: int


async def create_page(
    session: AsyncSession,
    dispatcher: Dispatcher,
    schedule: OnCallSchedule,
    *,
    severity: AlertSeverity,
    title: str,
    body: str,
    path: str | None = None,
    source_id: str | None = None,
    now: datetime | None = None,
) -> PageResult:
    """Page whoever is on call. With nobody on call the organisation admins are notified and
    the page starts EXHAUSTED, so it is still visible and acknowledgeable."""
    when = now or datetime.now(UTC)
    message = AlertMessage(severity, title, body, path)
    current = await on_call_now(session, schedule.id, when)
    page = OnCallPage(
        org_id=schedule.org_id,
        schedule_id=schedule.id,
        source_id=source_id,
        severity=severity,
        title=title[:200],
        body=body[:500],
        url=path,
        status=PageStatus.OPEN if current else PageStatus.EXHAUSTED,
        tier=current[0] if current else 0,
        notified_user_ids=current[1] if current else [],
        next_escalation_at=(
            when + timedelta(seconds=schedule.escalate_after_seconds) if current else None
        ),
    )
    session.add(page)
    await session.flush()
    if current:
        notified = await _notify(session, dispatcher, current[1], message, when)
    else:
        notified = await dispatcher.notify_admins(session, schedule.org_id, message, when)
    return PageResult(page, notified)


async def escalate_due(
    session: AsyncSession,
    dispatcher: Dispatcher,
    now: datetime | None = None,
    batch: int = ESCALATION_BATCH,
) -> int:
    """Escalate every OPEN page whose window ran out. Returns how many pages moved."""
    when = now or datetime.now(UTC)
    due = (
        (
            await session.execute(
                sa.select(OnCallPage)
                .where(OnCallPage.status == PageStatus.OPEN, OnCallPage.next_escalation_at <= when)
                .order_by(OnCallPage.next_escalation_at.asc())
                .limit(batch)
            )
        )
        .scalars()
        .all()
    )
    moved = 0
    for page in due:
        schedule = (
            await session.execute(
                sa.select(OnCallSchedule).where(OnCallSchedule.id == page.schedule_id)
            )
        ).scalar_one_or_none()
        message = AlertMessage(page.severity, page.title, page.body, page.url)
        nxt = (
            await on_call_now(session, schedule.id, when, min_tier=page.tier + 1)
            if schedule is not None and schedule.enabled
            else None
        )
        old_tier = page.tier
        if nxt is None:
            claim = await session.execute(
                sa.update(OnCallPage)
                .where(
                    OnCallPage.id == page.id,
                    OnCallPage.status == PageStatus.OPEN,
                    OnCallPage.tier == old_tier,
                )
                .values(
                    status=PageStatus.EXHAUSTED,
                    next_escalation_at=None,
                    escalation_count=page.escalation_count + 1,
                )
            )
            if rowcount(claim) == 0:
                continue
            await dispatcher.notify_admins(session, page.org_id, message, when)
            moved += 1
            continue
        window = schedule.escalate_after_seconds if schedule is not None else 300
        claim = await session.execute(
            sa.update(OnCallPage)
            .where(
                OnCallPage.id == page.id,
                OnCallPage.status == PageStatus.OPEN,
                OnCallPage.tier == old_tier,
            )
            .values(
                tier=nxt[0],
                notified_user_ids=nxt[1],
                next_escalation_at=when + timedelta(seconds=window),
                escalation_count=page.escalation_count + 1,
            )
        )
        if rowcount(claim) == 0:
            continue
        await _notify(session, dispatcher, nxt[1], message, when)
        moved += 1
    await session.flush()
    return moved


async def acknowledge(
    session: AsyncSession, page_id: str, *, org_id: str, user_id: str, is_admin: bool
) -> bool:
    """Stop escalation. Only a user who was paged, or an admin, may acknowledge."""
    page = (
        await session.execute(
            sa.select(OnCallPage).where(OnCallPage.id == page_id, OnCallPage.org_id == org_id)
        )
    ).scalar_one_or_none()
    if page is None or (not is_admin and user_id not in (page.notified_user_ids or [])):
        return False
    claim = await session.execute(
        sa.update(OnCallPage)
        .where(
            OnCallPage.id == page_id,
            OnCallPage.org_id == org_id,
            OnCallPage.status.in_([PageStatus.OPEN, PageStatus.EXHAUSTED]),
            OnCallPage.acked_at.is_(None),
        )
        .values(
            status=PageStatus.ACKED,
            acked_at=datetime.now(UTC),
            acked_by_id=user_id,
            next_escalation_at=None,
        )
    )
    if rowcount(claim) == 0:
        return False
    await audit.record(
        session,
        action="oncall.page_acknowledged",
        target_type="oncall_page",
        target_id=page_id,
        org_id=org_id,
        actor_id=user_id,
    )
    return True
