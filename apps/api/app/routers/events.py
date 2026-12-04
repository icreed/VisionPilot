"""Event feed, detail, feedback, and stats."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.orm import selectinload
from visionpilot_core.constants import CLIP_URL_TTL_SECONDS
from visionpilot_core.enums import EventStatus, FeedbackVerdict, MediaKind, MediaStatus
from visionpilot_core.presets import get_preset

from ..deps import CurrentUserDep, SessionDep, require_member
from ..models import (
    ActionDelivery,
    CameraSource,
    Event,
    Feedback,
    Trigger,
    User,
)
from ..pagination import paginate
from ..routers.sources import _source_out
from ..routers.triggers import _trigger_out
from ..schemas import (
    DeliveryOut,
    EventDetailOut,
    EventListItemOut,
    EventMediaOut,
    EventPageOut,
    EventStatsOut,
    FeedbackCreate,
    FeedbackOut,
    ModelBindingRefOut,
    SourceBriefOut,
    TopTriggerOut,
    TriggerActionRefOut,
    TriggerRefOut,
    UserBriefOut,
)
from ..services import audit

log = logging.getLogger(__name__)

router = APIRouter(
    prefix="/events",
    tags=["events"],
    dependencies=[Depends(require_member)],
)


def _preset_label(preset_id: str) -> str:
    """Users see the preset's label, never a model name."""
    preset = get_preset(preset_id)
    return preset.label if preset else "Detection"


@router.get("", response_model=EventPageOut)
async def list_events(
    request: Request,
    session: SessionDep,
    user: CurrentUserDep,
    source_id: Annotated[str | None, Query(alias="sourceId")] = None,
    trigger_id: Annotated[str | None, Query(alias="triggerId")] = None,
    status_filter: Annotated[EventStatus | None, Query(alias="status")] = None,
    since: Annotated[datetime | None, Query()] = None,
    min_confidence: Annotated[float | None, Query(alias="minConfidence", ge=0, le=1)] = None,
    limit: Annotated[int, Query(ge=1)] = 25,
    cursor: Annotated[str | None, Query()] = None,
) -> EventPageOut:
    """Cursor-paginated feed.

    Cursor rather than offset: the feed is append-heavy and constantly growing, and OFFSET both
    degrades on deep pages and silently skips rows when new events land between requests.
    """
    query = (
        sa.select(Event)
        .where(Event.org_id == user.org_id)
        .options(
            selectinload(Event.source),
            selectinload(Event.trigger),
            selectinload(Event.media),
        )
    )

    if source_id:
        query = query.where(Event.source_id == source_id)
    if trigger_id:
        query = query.where(Event.trigger_id == trigger_id)
    if status_filter:
        query = query.where(Event.status == status_filter)
    if since:
        query = query.where(Event.detected_at >= since)
    if min_confidence is not None:
        query = query.where(Event.confidence >= min_confidence)

    # Keyset on (detected_at, id): id breaks ties so two events in the same millisecond cannot
    # make the cursor loop or skip.
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=Event.detected_at,
        id_col=Event.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].detected_at, r[0].id),
        filters={
            "org": user.org_id,
            "s": source_id,
            "t": trigger_id,
            "st": status_filter.value if status_filter else None,
            "since": since.isoformat() if since else None,
            "c": min_confidence,
        },
    )
    page = [row[0] for row in rows]

    storage = getattr(request.app.state, "storage", None)
    items: list[EventListItemOut] = []

    for event in page:
        thumb = next(
            (
                m
                for m in event.media
                if m.kind is MediaKind.THUMBNAIL and m.status is MediaStatus.READY and m.storage_key
            ),
            None,
        ) or next(
            (
                m
                for m in event.media
                if m.kind is MediaKind.FRAME and m.status is MediaStatus.READY and m.storage_key
            ),
            None,
        )

        thumbnail_url = None
        if thumb is not None and storage is not None and thumb.storage_key:
            thumbnail_url = await storage.signed_get_url(thumb.storage_key)

        delivery_count = (
            await session.execute(
                sa.select(sa.func.count(ActionDelivery.id)).where(
                    ActionDelivery.event_id == event.id
                )
            )
        ).scalar_one()

        feedback_count = (
            await session.execute(
                sa.select(sa.func.count(Feedback.id)).where(Feedback.event_id == event.id)
            )
        ).scalar_one()

        items.append(
            EventListItemOut(
                id=event.id,
                status=event.status,
                stage=event.stage,
                confidence=event.confidence,
                summary=event.summary,
                captured_at=event.captured_at,
                detected_at=event.detected_at,
                source=SourceBriefOut(
                    id=event.source.id,
                    name=event.source.name,
                    location=event.source.location,
                ),
                trigger=TriggerRefOut(
                    id=event.trigger.id,
                    name=event.trigger.name,
                    preset_id=event.trigger.preset_id,
                    preset_label=_preset_label(event.trigger.preset_id),
                ),
                thumbnail_url=thumbnail_url,
                has_clip=any(
                    m.kind is MediaKind.CLIP and m.status is MediaStatus.READY for m in event.media
                ),
                clip_pending=any(
                    m.kind is MediaKind.CLIP and m.status is MediaStatus.PENDING
                    for m in event.media
                ),
                delivery_count=delivery_count,
                has_feedback=feedback_count > 0,
            )
        )

    return EventPageOut(
        items=items,
        next_cursor=next_cursor,
    )


@router.get("/stats", response_model=EventStatsOut)
async def event_stats(
    session: SessionDep,
    user: CurrentUserDep,
    days: Annotated[int, Query(ge=1, le=90)] = 7,
) -> EventStatsOut:
    since = datetime.now(UTC) - timedelta(days=days)

    by_status_rows = (
        await session.execute(
            sa.select(Event.status, sa.func.count(Event.id))
            .where(Event.org_id == user.org_id, Event.detected_at >= since)
            .group_by(Event.status)
        )
    ).all()

    top_rows = (
        await session.execute(
            sa.select(Event.trigger_id, sa.func.count(Event.id).label("c"))
            .where(Event.org_id == user.org_id, Event.detected_at >= since)
            .group_by(Event.trigger_id)
            .order_by(sa.desc("c"))
            .limit(10)
        )
    ).all()

    total = (
        await session.execute(
            sa.select(sa.func.count(Event.id)).where(
                Event.org_id == user.org_id, Event.detected_at >= since
            )
        )
    ).scalar_one()

    false_positives = (
        await session.execute(
            sa.select(sa.func.count(Feedback.id))
            .join(Event, Event.id == Feedback.event_id)
            .where(
                Feedback.verdict == FeedbackVerdict.FALSE_POSITIVE,
                Event.org_id == user.org_id,
                Event.detected_at >= since,
            )
        )
    ).scalar_one()

    names = {}
    if top_rows:
        rows = (
            await session.execute(
                sa.select(Trigger.id, Trigger.name).where(Trigger.id.in_([r[0] for r in top_rows]))
            )
        ).all()
        names = dict(rows)

    return EventStatsOut(
        window_days=days,
        total=total,
        by_status={s.value: c for s, c in by_status_rows},
        top_triggers=[
            TopTriggerOut(trigger_id=tid, name=names.get(tid, "Unknown"), count=count)
            for tid, count in top_rows
        ],
        false_positives=false_positives,
        precision_estimate=(round(1 - false_positives / total, 3) if total > 0 else None),
    )


@router.get("/{event_id}", response_model=EventDetailOut)
async def get_event(
    event_id: str, request: Request, session: SessionDep, user: CurrentUserDep
) -> EventDetailOut:
    event = (
        await session.execute(
            sa.select(Event)
            .where(Event.id == event_id, Event.org_id == user.org_id)
            .options(
                selectinload(Event.source).selectinload(CameraSource.zones),
                selectinload(Event.trigger).selectinload(Trigger.zones),
                selectinload(Event.trigger).selectinload(Trigger.actions),
                selectinload(Event.trigger).selectinload(Trigger.source),
                selectinload(Event.media),
                selectinload(Event.deliveries).selectinload(ActionDelivery.trigger_action),
                selectinload(Event.deliveries).selectinload(ActionDelivery.confirmed_by),
                selectinload(Event.feedback).selectinload(Feedback.user),
                selectinload(Event.model_binding),
            )
        )
    ).scalar_one_or_none()

    if event is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Event not found")

    storage = getattr(request.app.state, "storage", None)
    media: list[EventMediaOut] = []
    for m in event.media:
        url = None
        if m.status is MediaStatus.READY and m.storage_key and storage is not None:
            ttl = CLIP_URL_TTL_SECONDS if m.kind is MediaKind.CLIP else None
            url = (
                await storage.signed_get_url(m.storage_key, ttl)
                if ttl
                else await storage.signed_get_url(m.storage_key)
            )
        media.append(
            EventMediaOut(
                id=m.id,
                kind=m.kind,
                status=m.status,
                duration_ms=m.duration_ms,
                width=m.width,
                height=m.height,
                fail_reason=m.fail_reason,
                url=url,
            )
        )

    return EventDetailOut(
        id=event.id,
        status=event.status,
        stage=event.stage,
        confidence=event.confidence,
        summary=event.summary,
        captured_at=event.captured_at,
        detected_at=event.detected_at,
        preset_label=_preset_label(event.trigger.preset_id),
        detections=dict(event.detections or {}),
        source=_source_out(event.source),
        trigger=_trigger_out(event.trigger),
        media=media,
        deliveries=[
            DeliveryOut(
                id=d.id,
                status=d.status,
                target=d.target,
                attempts=d.attempts,
                error=d.error,
                sent_at=d.sent_at,
                acked_at=d.acked_at,
                confirmed_at=d.confirmed_at,
                trigger_action=TriggerActionRefOut(
                    type=d.trigger_action.type, tier=d.trigger_action.tier
                ),
                confirmed_by=(
                    UserBriefOut(
                        id=d.confirmed_by.id,
                        name=d.confirmed_by.name,
                        email=d.confirmed_by.email,
                    )
                    if d.confirmed_by
                    else None
                ),
            )
            for d in event.deliveries
        ],
        feedback=[
            FeedbackOut(
                id=f.id,
                verdict=f.verdict,
                note=f.note,
                user=UserBriefOut(id=f.user.id, name=f.user.name, email=f.user.email),
            )
            for f in event.feedback
        ],
        model_binding=(
            ModelBindingRefOut(
                id=event.model_binding.id,
                capability=event.model_binding.capability,
                version=event.model_binding.version,
            )
            if event.model_binding
            else None
        ),
    )


async def _learn_from_feedback(
    request: Request, session: SessionDep, org_id: str, source_id: str, user_id: str
) -> None:
    """Take one automatic threshold step when feature.feedback_thresholds is on.

    Best effort: the verdict is already committed, so a failure here is logged and ignored.
    """
    from ..models import Organization
    from ..services import feedback_learning
    from ..services.flags import EvalContext

    try:
        plan = (
            await session.execute(sa.select(Organization.plan).where(Organization.id == org_id))
        ).scalar_one_or_none()
        ctx = EvalContext(user_id=user_id, org_id=org_id, plan=plan)
        if not await request.app.state.flags.is_enabled(
            session, feedback_learning.THRESHOLD_FLAG, ctx
        ):
            return
        _, changed = await feedback_learning.recompute(session, org_id, source_id)
        if changed:
            await audit.record(
                session,
                action="feedback_threshold.adjusted",
                target_type="camera_source",
                target_id=source_id,
                org_id=org_id,
                actor_id=None,
                metadata={"trigger": "feedback"},
            )
        await session.commit()
    except Exception as exc:  # noqa: BLE001
        await session.rollback()
        log.warning("feedback threshold update failed: %s", exc)


@router.post("/{event_id}/feedback", response_model=FeedbackOut)
async def submit_feedback(
    event_id: str,
    body: FeedbackCreate,
    request: Request,
    session: SessionDep,
    user: CurrentUserDep,
) -> FeedbackOut:
    """Record a true/false-positive verdict.

    This is the only source of labelled data for per-preset fine-tuning, and clips age out with
    retention — a verdict not captured now can never be recovered. Hence a MEMBER can submit it,
    not just an admin.
    """
    event = (
        await session.execute(
            sa.select(Event).where(Event.id == event_id, Event.org_id == user.org_id)
        )
    ).scalar_one_or_none()
    if event is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Event not found")

    existing = (
        await session.execute(
            sa.select(Feedback).where(Feedback.event_id == event_id, Feedback.user_id == user.id)
        )
    ).scalar_one_or_none()

    if existing is not None:
        existing.verdict = body.verdict
        existing.note = body.note
        record = existing
    else:
        record = Feedback(
            event_id=event_id,
            user_id=user.id,
            verdict=body.verdict,
            note=body.note,
        )
        session.add(record)

    # A false positive drops the event out of the active feed.
    if body.verdict is FeedbackVerdict.FALSE_POSITIVE:
        event.status = EventStatus.DISMISSED

    await session.flush()
    await session.commit()
    await _learn_from_feedback(request, session, user.org_id, event.source_id, user.id)

    db_user = await session.get(User, user.id)
    return FeedbackOut(
        id=record.id,
        verdict=record.verdict,
        note=record.note,
        user=UserBriefOut(
            id=user.id,
            name=db_user.name if db_user else None,
            email=user.email,
        ),
    )
