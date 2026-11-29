"""Evaluation harness (P6-05) and custom detectors (P6-08), stored per organisation.

Every query carries ``org_id``. Tenant text is sanitised before it is stored and again before it
reaches a judge. A custom detector is a name, a prompt, a threshold and positive and negative
example descriptions. It cannot be published until an evaluation run for its current revision
meets the precision and recall thresholds on a set with enough items of each label, and an admin
confirms. A published detector is a tenant-only preset: it is listed for its own organisation
and never added to the global preset registry. Identity, biometric and protected-trait detectors
are rejected by ``check_detector_text``. A trained classifier is a later step.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from visionpilot_core.evaluation import (
    MIN_EVAL_ITEMS,
    MIN_EVAL_PER_LABEL,
    MIN_EXAMPLES_PER_LABEL,
    MIN_PRECISION,
    MIN_RECALL,
    DetectorTextRejected,
    Judge,
    ProviderNotConfigured,
    build_judge,
    check_detector_text,
    clean_item,
    clean_prompt,
    passes_thresholds,
    run_eval,
)
from visionpilot_core.presets import get_preset

from ..config import get_settings
from ..models import CustomDetector, DetectorExample, EvalItem, EvalRun, EvalSet
from . import audit

EVAL_FLAG = "feature.eval_harness"
DETECTOR_FLAG = "feature.custom_detectors"

CUSTOM_PRESET = "custom"
MAX_SETS = 20
MAX_ITEMS_PER_SET = 200
MAX_DETECTORS = 20
MAX_EXAMPLES_PER_LABEL = 20
#: Evaluation runs per organisation per hour. Enforced by the routers with the rate limiter.
RUNS_PER_HOUR = 30


class EvalError(ValueError):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def get_judge() -> Judge:
    try:
        return build_judge(get_settings().EVAL_PROVIDER)
    except ProviderNotConfigured as exc:
        raise EvalError(503, str(exc)) from None


def _deny(*texts: str | None) -> None:
    try:
        check_detector_text(*texts)
    except DetectorTextRejected as exc:
        raise EvalError(400, str(exc)) from None


# ---------------------------------------------------------------- sets


async def get_set(session: AsyncSession, org_id: str, set_id: str) -> EvalSet:
    row = (
        await session.execute(
            sa.select(EvalSet).where(EvalSet.id == set_id, EvalSet.org_id == org_id)
        )
    ).scalar_one_or_none()
    if row is None:
        raise EvalError(404, "Evaluation set not found")
    return row


async def item_count(session: AsyncSession, org_id: str, set_id: str) -> int:
    return int(
        (
            await session.execute(
                sa.select(sa.func.count(EvalItem.id)).where(
                    EvalItem.org_id == org_id, EvalItem.set_id == set_id
                )
            )
        ).scalar_one()
    )


async def create_set(
    session: AsyncSession, org_id: str, user_id: str | None, name: str, preset_id: str
) -> EvalSet:
    clean_name = clean_item(name)[:80]
    if not clean_name:
        raise EvalError(400, "A set needs a name")
    if preset_id != CUSTOM_PRESET and get_preset(preset_id) is None:
        raise EvalError(400, f"Unknown preset {preset_id!r}")
    count = (
        await session.execute(sa.select(sa.func.count(EvalSet.id)).where(EvalSet.org_id == org_id))
    ).scalar_one()
    if count >= MAX_SETS:
        raise EvalError(409, f"At most {MAX_SETS} evaluation sets per organisation")
    row = EvalSet(org_id=org_id, name=clean_name, preset_id=preset_id, created_by=user_id)
    session.add(row)
    await session.flush()
    return row


async def add_items(
    session: AsyncSession, org_id: str, eval_set: EvalSet, items: list[tuple[str, bool]]
) -> list[EvalItem]:
    cleaned = [(clean_item(text), bool(expected)) for text, expected in items]
    if any(not text for text, _ in cleaned):
        raise EvalError(400, "Every item needs a description")
    if await item_count(session, org_id, eval_set.id) + len(cleaned) > MAX_ITEMS_PER_SET:
        raise EvalError(409, f"At most {MAX_ITEMS_PER_SET} items per set")
    rows = [
        EvalItem(org_id=org_id, set_id=eval_set.id, description=text, expected=expected)
        for text, expected in cleaned
    ]
    session.add_all(rows)
    await session.flush()
    return rows


async def _items(session: AsyncSession, org_id: str, set_id: str) -> list[EvalItem]:
    return list(
        (
            await session.execute(
                sa.select(EvalItem)
                .where(EvalItem.org_id == org_id, EvalItem.set_id == set_id)
                .order_by(EvalItem.created_at, EvalItem.id)
                .limit(MAX_ITEMS_PER_SET)
            )
        )
        .scalars()
        .all()
    )


async def run_set(
    session: AsyncSession,
    org_id: str,
    user_id: str | None,
    eval_set: EvalSet,
    *,
    prompt: str,
    threshold: float,
    judge: Judge,
    detector: CustomDetector | None = None,
) -> EvalRun:
    """Run ``prompt`` and ``threshold`` over the set, store and return the result."""
    clean = clean_prompt(prompt)
    if not clean:
        raise EvalError(400, "A prompt is required")
    _deny(clean)
    items = await _items(session, org_id, eval_set.id)
    if not items:
        raise EvalError(409, "The evaluation set has no items")
    positives: list[str] = []
    negatives: list[str] = []
    if detector is not None:
        examples = await _examples(session, org_id, detector.id)
        positives = [e.description for e in examples if e.label == "positive"]
        negatives = [e.description for e in examples if e.label == "negative"]
    metrics = await run_eval(
        judge,
        [(i.description, i.expected) for i in items],
        prompt=clean,
        threshold=threshold,
        positives=positives,
        negatives=negatives,
    )
    data = metrics.as_dict()
    run = EvalRun(
        org_id=org_id,
        set_id=eval_set.id,
        detector_id=detector.id if detector else None,
        detector_revision=detector.revision if detector else None,
        preset_id=eval_set.preset_id,
        prompt=clean,
        threshold=threshold,
        judge=judge.name,
        metrics=data,
        passed=passes_thresholds(data),
        created_by=user_id,
    )
    session.add(run)
    await session.flush()
    return run


async def get_run(session: AsyncSession, org_id: str, run_id: str) -> EvalRun:
    row = (
        await session.execute(
            sa.select(EvalRun).where(EvalRun.id == run_id, EvalRun.org_id == org_id)
        )
    ).scalar_one_or_none()
    if row is None:
        raise EvalError(404, "Evaluation run not found")
    return row


# ---------------------------------------------------------------- detectors


async def get_detector(session: AsyncSession, org_id: str, detector_id: str) -> CustomDetector:
    row = (
        await session.execute(
            sa.select(CustomDetector).where(
                CustomDetector.id == detector_id, CustomDetector.org_id == org_id
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise EvalError(404, "Detector not found")
    return row


async def _examples(session: AsyncSession, org_id: str, detector_id: str) -> list[DetectorExample]:
    return list(
        (
            await session.execute(
                sa.select(DetectorExample)
                .where(DetectorExample.org_id == org_id, DetectorExample.detector_id == detector_id)
                .order_by(DetectorExample.created_at, DetectorExample.id)
            )
        )
        .scalars()
        .all()
    )


def _touch(detector: CustomDetector) -> None:
    """Any change invalidates earlier validation. A published detector is withdrawn."""
    detector.revision += 1
    detector.status = "draft"
    detector.last_run_id = None
    detector.published_by = None
    detector.published_at = None


async def create_detector(
    session: AsyncSession,
    org_id: str,
    user_id: str | None,
    name: str,
    prompt: str,
    threshold: float,
) -> CustomDetector:
    clean_name = clean_item(name)[:80]
    clean = clean_prompt(prompt)
    if not clean_name or not clean:
        raise EvalError(400, "A detector needs a name and a prompt")
    _deny(clean_name, clean)
    count = (
        await session.execute(
            sa.select(sa.func.count(CustomDetector.id)).where(CustomDetector.org_id == org_id)
        )
    ).scalar_one()
    if count >= MAX_DETECTORS:
        raise EvalError(409, f"At most {MAX_DETECTORS} detectors per organisation")
    row = CustomDetector(
        org_id=org_id, name=clean_name, prompt=clean, threshold=threshold, created_by=user_id
    )
    session.add(row)
    await session.flush()
    return row


async def update_detector(
    detector: CustomDetector,
    *,
    name: str | None,
    prompt: str | None,
    threshold: float | None,
) -> None:
    if name is not None:
        clean_name = clean_item(name)[:80]
        if not clean_name:
            raise EvalError(400, "A detector needs a name")
        _deny(clean_name)
        detector.name = clean_name
    if prompt is not None:
        clean = clean_prompt(prompt)
        if not clean:
            raise EvalError(400, "A detector needs a prompt")
        _deny(clean)
        detector.prompt = clean
    if threshold is not None:
        detector.threshold = threshold
    _touch(detector)


async def add_example(
    session: AsyncSession, org_id: str, detector: CustomDetector, label: str, description: str
) -> DetectorExample:
    if label not in ("positive", "negative"):
        raise EvalError(400, "label must be positive or negative")
    clean = clean_item(description)
    if not clean:
        raise EvalError(400, "An example needs a description")
    _deny(clean)
    count = (
        await session.execute(
            sa.select(sa.func.count(DetectorExample.id)).where(
                DetectorExample.org_id == org_id,
                DetectorExample.detector_id == detector.id,
                DetectorExample.label == label,
            )
        )
    ).scalar_one()
    if count >= MAX_EXAMPLES_PER_LABEL:
        raise EvalError(409, f"At most {MAX_EXAMPLES_PER_LABEL} {label} examples")
    row = DetectorExample(org_id=org_id, detector_id=detector.id, label=label, description=clean)
    session.add(row)
    _touch(detector)
    await session.flush()
    return row


async def remove_example(
    session: AsyncSession, org_id: str, detector: CustomDetector, example_id: str
) -> None:
    row = (
        await session.execute(
            sa.select(DetectorExample).where(
                DetectorExample.id == example_id,
                DetectorExample.org_id == org_id,
                DetectorExample.detector_id == detector.id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise EvalError(404, "Example not found")
    await session.delete(row)
    _touch(detector)


async def validate_detector(
    session: AsyncSession,
    org_id: str,
    user_id: str | None,
    detector: CustomDetector,
    eval_set: EvalSet,
    judge: Judge,
) -> EvalRun:
    """Evaluate the detector. Marks it ``validated`` when the run meets the thresholds."""
    counts = dict(
        (
            await session.execute(
                sa.select(DetectorExample.label, sa.func.count(DetectorExample.id))
                .where(DetectorExample.org_id == org_id, DetectorExample.detector_id == detector.id)
                .group_by(DetectorExample.label)
            )
        ).all()
    )
    for label in ("positive", "negative"):
        if counts.get(label, 0) < MIN_EXAMPLES_PER_LABEL:
            raise EvalError(409, f"At least {MIN_EXAMPLES_PER_LABEL} {label} examples are required")
    items = await _items(session, org_id, eval_set.id)
    pos = sum(1 for i in items if i.expected)
    neg = len(items) - pos
    if len(items) < MIN_EVAL_ITEMS or pos < MIN_EVAL_PER_LABEL or neg < MIN_EVAL_PER_LABEL:
        raise EvalError(
            409,
            f"The evaluation set needs at least {MIN_EVAL_ITEMS} items with "
            f"{MIN_EVAL_PER_LABEL} of each label",
        )
    run = await run_set(
        session,
        org_id,
        user_id,
        eval_set,
        prompt=detector.prompt,
        threshold=detector.threshold,
        judge=judge,
        detector=detector,
    )
    detector.last_run_id = run.id
    detector.status = "validated" if run.passed else "draft"
    return run


async def publish_detector(
    session: AsyncSession,
    org_id: str,
    user_id: str,
    detector: CustomDetector,
    *,
    confirm: bool,
    ip: str | None = None,
) -> None:
    if not confirm:
        raise EvalError(400, "Publishing needs explicit confirmation")
    if detector.status == "published":
        raise EvalError(409, "Already published")
    run = await get_run(session, org_id, detector.last_run_id) if detector.last_run_id else None
    if (
        detector.status != "validated"
        or run is None
        or not run.passed
        or run.detector_id != detector.id
        or run.detector_revision != detector.revision
    ):
        raise EvalError(
            409,
            f"Run an evaluation that reaches precision {MIN_PRECISION} and recall "
            f"{MIN_RECALL} on the current version before publishing",
        )
    _deny(detector.name, detector.prompt)
    detector.status = "published"
    detector.published_by = user_id
    detector.published_at = datetime.now(UTC)
    await audit.record(
        session,
        action="custom_detector.published",
        target_type="custom_detector",
        target_id=detector.id,
        org_id=org_id,
        actor_id=user_id,
        metadata={"runId": run.id, "revision": detector.revision},
        ip=ip,
    )


def preset_descriptor(detector: CustomDetector) -> dict[str, Any]:
    """Shape of a tenant preset. Its id never collides with a built-in preset id."""
    return {
        "id": f"custom:{detector.id}",
        "label": detector.name,
        "description": detector.prompt,
        "scope": "tenant",
        "defaultConfidenceThreshold": detector.threshold,
    }


# ---------------------------------------------------------------- retention


async def prune_runs(session: AsyncSession, *, now: datetime | None = None) -> int:
    """Delete stored runs older than ``EVAL_RUN_RETENTION_DAYS`` for organisations not on hold.

    A run that is the current evidence for a published detector is kept until the detector
    changes or is deleted.
    """
    from datetime import timedelta

    from . import compliance

    cutoff = (now or datetime.now(UTC)) - timedelta(days=get_settings().EVAL_RUN_RETENTION_DAYS)
    in_use = sa.select(CustomDetector.last_run_id).where(CustomDetector.last_run_id.is_not(None))
    result = await session.execute(
        sa.delete(EvalRun).where(
            EvalRun.created_at < cutoff,
            EvalRun.org_id.not_in(compliance.held_orgs_subquery()),
            EvalRun.id.not_in(in_use),
        )
    )
    return int(result.rowcount or 0)  # type: ignore[attr-defined]
