"""Feedback learning (P6-01 thresholds, P6-02 few-shot examples).

Thresholds. Each camera has an offset added to its triggers' own confidence threshold. The
offset moves only when all of these hold:

* at least ``MIN_SAMPLES`` true or false positive verdicts arrived since the last change
  (``UNSURE`` is ignored),
* the false positive share is at or above ``RAISE_AT`` (offset goes up by ``STEP``) or at or
  below ``LOWER_AT`` (offset goes down by ``STEP``). Between the two nothing changes, which is
  the hysteresis that stops the value flapping,
* the last change is at least ``MIN_INTERVAL`` old, so the offset moves at most ``STEP`` per day,
* the result stays inside ``[-MAX_ABS, MAX_ABS]``, and the effective threshold inside
  ``[FLOOR, CEILING]``,
* the camera is not frozen by a manual override.

Examples. A confirmed or rejected event can be attached to its camera, capped in number and in
text size, and only when a person already gave a matching verdict on that event. The prompt block
is rendered by ``visionpilot_core.fewshot`` from this tenant's rows only.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from visionpilot_core.enums import FeedbackVerdict, MediaKind
from visionpilot_core.fewshot import (
    CONFIRMED,
    MAX_DESCRIPTION_CHARS,
    MAX_EXAMPLES,
    REJECTED,
    render_block,
    sanitize_text,
)

from ..models import (
    CameraSource,
    CameraThreshold,
    CameraThresholdHistory,
    Event,
    EventMedia,
    Feedback,
    FewshotExample,
)

MIN_SAMPLES = 10
RAISE_AT = 0.6
LOWER_AT = 0.2
STEP = 0.02
MAX_ABS = 0.10
MIN_INTERVAL = timedelta(days=1)
WINDOW = timedelta(days=30)
FLOOR = 0.05
CEILING = 0.99

THRESHOLD_FLAG = "feature.feedback_thresholds"
FEWSHOT_FLAG = "feature.fewshot_examples"


_VERDICT_LABEL = {
    FeedbackVerdict.TRUE_POSITIVE: CONFIRMED,
    FeedbackVerdict.FALSE_POSITIVE: REJECTED,
}


class LearningError(ValueError):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def effective_threshold(base: float, adjustment: float) -> float:
    return min(CEILING, max(FLOOR, base + adjustment))


def clamp_adjustment(value: float) -> float:
    return round(min(MAX_ABS, max(-MAX_ABS, value)), 4)


async def current_adjustment(session: AsyncSession, org_id: str, source_id: str) -> float:
    value = (
        await session.execute(
            sa.select(CameraThreshold.adjustment).where(
                CameraThreshold.org_id == org_id, CameraThreshold.source_id == source_id
            )
        )
    ).scalar_one_or_none()
    return float(value) if value is not None else 0.0


async def _row(session: AsyncSession, org_id: str, source_id: str) -> CameraThreshold:
    row = (
        await session.execute(
            sa.select(CameraThreshold).where(
                CameraThreshold.org_id == org_id, CameraThreshold.source_id == source_id
            )
        )
    ).scalar_one_or_none()
    if row is None:
        row = CameraThreshold(org_id=org_id, source_id=source_id, adjustment=0.0, override=False)
        session.add(row)
        await session.flush()
    return row


def _history(
    row: CameraThreshold,
    old: float,
    reason: str,
    tp: int,
    fp: int,
    actor_id: str | None,
) -> CameraThresholdHistory:
    return CameraThresholdHistory(
        org_id=row.org_id,
        source_id=row.source_id,
        old_adjustment=old,
        new_adjustment=row.adjustment,
        reason=reason,
        true_positives=tp,
        false_positives=fp,
        actor_id=actor_id,
    )


async def verdict_counts(
    session: AsyncSession, org_id: str, source_id: str, since: datetime
) -> tuple[int, int]:
    rows = (
        await session.execute(
            sa.select(Feedback.verdict, sa.func.count(Feedback.id))
            .join(Event, Event.id == Feedback.event_id)
            .where(
                Event.org_id == org_id,
                Event.source_id == source_id,
                Feedback.created_at >= since,
                Feedback.verdict.in_(
                    [FeedbackVerdict.TRUE_POSITIVE, FeedbackVerdict.FALSE_POSITIVE]
                ),
            )
            .group_by(Feedback.verdict)
        )
    ).all()
    counts = {verdict: int(n) for verdict, n in rows}
    return (
        counts.get(FeedbackVerdict.TRUE_POSITIVE, 0),
        counts.get(FeedbackVerdict.FALSE_POSITIVE, 0),
    )


async def recompute(
    session: AsyncSession, org_id: str, source_id: str, *, now: datetime | None = None
) -> tuple[CameraThreshold, bool]:
    """Apply one automatic step if the rules allow. The caller commits."""
    now = now or datetime.now(UTC)
    row = await _row(session, org_id, source_id)
    if row.override:
        return row, False
    last = _aware(row.last_adjusted_at)
    if last is not None and now - last < MIN_INTERVAL:
        return row, False
    since = max(now - WINDOW, last) if last is not None else now - WINDOW
    tp, fp = await verdict_counts(session, org_id, source_id, since)
    total = tp + fp
    if total < MIN_SAMPLES:
        return row, False
    fp_rate = fp / total
    if fp_rate >= RAISE_AT:
        target = row.adjustment + STEP
    elif fp_rate <= LOWER_AT:
        target = row.adjustment - STEP
    else:
        return row, False
    target = clamp_adjustment(target)
    if target == row.adjustment:
        return row, False
    old = row.adjustment
    row.adjustment = target
    row.last_adjusted_at = now
    session.add(_history(row, old, "auto", tp, fp, None))
    await session.flush()
    return row, True


async def set_override(
    session: AsyncSession, org_id: str, source_id: str, adjustment: float, actor_id: str
) -> CameraThreshold:
    if abs(adjustment) > MAX_ABS:
        raise LearningError(422, f"adjustment must be within +/-{MAX_ABS}")
    row = await _row(session, org_id, source_id)
    old = row.adjustment
    row.adjustment = round(adjustment, 4)
    row.override = True
    row.last_adjusted_at = datetime.now(UTC)
    session.add(_history(row, old, "override", 0, 0, actor_id))
    await session.flush()
    return row


async def reset(
    session: AsyncSession, org_id: str, source_id: str, actor_id: str
) -> CameraThreshold:
    row = await _row(session, org_id, source_id)
    old = row.adjustment
    row.adjustment = 0.0
    row.override = False
    row.last_adjusted_at = datetime.now(UTC)
    session.add(_history(row, old, "reset", 0, 0, actor_id))
    await session.flush()
    return row


# ------------------------------------------------------------------ few-shot examples


async def add_example(
    session: AsyncSession,
    org_id: str,
    source_id: str,
    event_id: str,
    label: str,
    actor_id: str,
) -> FewshotExample:
    """Attach an event to its camera. Needs a human verdict on the event that agrees."""
    event = (
        await session.execute(
            sa.select(Event).where(
                Event.id == event_id, Event.org_id == org_id, Event.source_id == source_id
            )
        )
    ).scalar_one_or_none()
    if event is None:
        raise LearningError(404, "Event not found on this camera")
    verdicts = (
        (await session.execute(sa.select(Feedback.verdict).where(Feedback.event_id == event_id)))
        .scalars()
        .all()
    )
    if not any(_VERDICT_LABEL.get(v) == label for v in verdicts):
        raise LearningError(409, "The event needs a matching true or false positive verdict first")
    existing = (
        await session.execute(
            sa.select(FewshotExample.id).where(
                FewshotExample.source_id == source_id, FewshotExample.event_id == event_id
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise LearningError(409, "Event is already an example for this camera")
    count = (
        await session.execute(
            sa.select(sa.func.count(FewshotExample.id)).where(
                FewshotExample.org_id == org_id, FewshotExample.source_id == source_id
            )
        )
    ).scalar_one()
    if count >= MAX_EXAMPLES:
        raise LearningError(409, f"A camera holds at most {MAX_EXAMPLES} examples")
    frame_key = (
        await session.execute(
            sa.select(EventMedia.storage_key)
            .where(EventMedia.event_id == event_id, EventMedia.kind == MediaKind.FRAME)
            .limit(1)
        )
    ).scalar_one_or_none()
    example = FewshotExample(
        org_id=org_id,
        source_id=source_id,
        event_id=event_id,
        label=label,
        frame_key=frame_key,
        description=sanitize_text(event.summary, MAX_DESCRIPTION_CHARS),
        created_by=actor_id,
    )
    session.add(example)
    await session.flush()
    return example


async def render_for_source(session: AsyncSession, org_id: str, source_id: str) -> str | None:
    """The delimited prompt block for one camera, built from this org's rows only."""
    name = (
        await session.execute(
            sa.select(CameraSource.name).where(
                CameraSource.id == source_id, CameraSource.org_id == org_id
            )
        )
    ).scalar_one_or_none()
    if name is None:
        return None
    rows = (
        await session.execute(
            sa.select(FewshotExample.label, FewshotExample.description)
            .where(FewshotExample.org_id == org_id, FewshotExample.source_id == source_id)
            .order_by(FewshotExample.created_at, FewshotExample.id)
            .limit(MAX_EXAMPLES)
        )
    ).all()
    return render_block(name, [(label, description) for label, description in rows])


async def prune_orphan_examples(session: AsyncSession) -> int:
    """Delete examples whose event no longer exists (SQLite does not enforce the cascade)."""
    result = await session.execute(
        sa.delete(FewshotExample)
        .where(~sa.exists().where(Event.id == FewshotExample.event_id))
        .execution_options(synchronize_session=False)
    )
    return int(getattr(result, "rowcount", 0) or 0)
