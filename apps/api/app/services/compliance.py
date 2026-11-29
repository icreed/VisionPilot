"""Tenant data export, deletion, legal hold and retention (P5-21 to P5-23).

Export (GDPR Art. 15 and 20, CCPA right to know): an asynchronous job writes one ZIP with the
organisation's events, configuration and a media manifest (and the media files up to a size cap)
to object storage. The download link is a signed URL created on request and valid for minutes.

Deletion (GDPR Art. 17, CCPA right to delete): a request, a grace period in which the owner can
cancel, then a hard delete of objects and rows in bounded batches, a receipt that holds counts
only, and an audit tombstone. A legal hold stops both the retention reapers and the deletion.
"""

from __future__ import annotations

import io
import json
import logging
import tempfile
import zipfile
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import IO, Any, Protocol

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from ..db import rowcount, session_scope
from ..models import (
    AuditLog,
    Base,
    CameraSource,
    CameraThreshold,
    CameraThresholdHistory,
    ConnectorClip,
    ConnectorDiscovery,
    CustomDetector,
    DataExport,
    DeletionRequest,
    DetectorExample,
    Device,
    EvalItem,
    EvalRun,
    EvalSet,
    Event,
    EventEmbedding,
    EventMedia,
    FewshotExample,
    Incident,
    IncidentEvent,
    LegalHold,
    MonitoringForward,
    MonitoringIntegration,
    NlDraft,
    Organization,
    PrivacyMask,
    PublicApiKey,
    Trigger,
    TriggerAction,
    User,
    WebhookEndpoint,
    Zone,
)
from .email import EmailSender, OutboundEmail, send_safely
from .planlimits import (
    EVENT_RETENTION_MAX_DAYS,
    MEDIA_RETENTION_MAX_DAYS,
    MIN_RETENTION_DAYS,
    plan_setting,
)

log = logging.getLogger(__name__)

BATCH = 1000
#: Column names never written to an export.
_SECRET_MARKERS = ("hash", "secret", "encrypted", "password", "token", "totp")
STALE_RUNNING = timedelta(minutes=30)


class StorageLike(Protocol):
    async def put_bytes(self, key: str, body: bytes, content_type: str) -> None: ...

    async def put_file(self, key: str, fileobj: IO[bytes], content_type: str) -> None:
        """Streaming upload. Exports use this so an archive is never held as one bytes object."""
        ...

    async def get_bytes(self, key: str) -> bytes: ...

    async def signed_get_url(self, key: str, ttl_seconds: int = ...) -> str: ...

    async def delete_objects(self, keys: list[str]) -> int: ...


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


# ---------------------------------------------------------------- legal hold


async def active_hold(session: AsyncSession, org_id: str) -> LegalHold | None:
    return (
        await session.execute(
            sa.select(LegalHold)
            .where(LegalHold.org_id == org_id, LegalHold.released_at.is_(None))
            .limit(1)
        )
    ).scalar_one_or_none()


def held_orgs_subquery() -> sa.Select:
    """Org ids under an active hold, for ``Organization.id.not_in(...)`` in the reapers."""
    return sa.select(LegalHold.org_id).where(LegalHold.released_at.is_(None))


# ---------------------------------------------------------------- retention


class RetentionError(ValueError):
    pass


async def retention_bounds(session: AsyncSession, org_id: str) -> dict[str, int]:
    return {
        "minDays": MIN_RETENTION_DAYS,
        "mediaMaxDays": await plan_setting(session, org_id, MEDIA_RETENTION_MAX_DAYS),
        "eventMaxDays": await plan_setting(session, org_id, EVENT_RETENTION_MAX_DAYS),
    }


def _check(days: int, maximum: int, label: str) -> int:
    if not MIN_RETENTION_DAYS <= days <= maximum:
        raise RetentionError(
            f"{label} must be between {MIN_RETENTION_DAYS} and {maximum} days on your plan"
        )
    return days


async def set_org_retention(
    session: AsyncSession,
    org: Organization,
    *,
    media_days: int | None,
    event_days: int | None,
) -> None:
    bounds = await retention_bounds(session, org.id)
    if media_days is not None:
        org.media_retention_days = _check(media_days, bounds["mediaMaxDays"], "Media retention")
    if event_days is not None:
        org.event_retention_days = _check(event_days, bounds["eventMaxDays"], "Event retention")


async def set_camera_retention(
    session: AsyncSession, source: CameraSource, days: int | None
) -> None:
    """``None`` clears the override. A camera may not keep footage longer than the plan allows."""
    if days is None:
        source.retention_days = None
        return
    bounds = await retention_bounds(session, source.org_id)
    source.retention_days = _check(days, bounds["mediaMaxDays"], "Camera retention")


async def media_days_for(session: AsyncSession, org_id: str, source_id: str) -> int:
    """Retention for new media: camera override, else the organisation default (30 if unset)."""
    row = (
        await session.execute(
            sa.select(CameraSource.retention_days, Organization.media_retention_days)
            .join(Organization, Organization.id == CameraSource.org_id)
            .where(CameraSource.id == source_id, CameraSource.org_id == org_id)
        )
    ).first()
    if row is None:
        return 30
    return int(row[0] or row[1] or 30)


async def shorten_media_expiry(
    session: AsyncSession, org_id: str, *, source_id: str | None, days: int, max_batches: int = 200
) -> int:
    """Pull forward ``expires_at`` of existing media when retention is lowered.

    Rows are updated to ``created_at + days`` only when that is earlier than the current expiry,
    so raising retention never extends footage that was promised a shorter life. Walks the org's
    media by id in batches. The reaper then deletes what is due.
    """
    changed = 0
    last = ""
    for _ in range(max_batches):
        stmt = (
            sa.select(EventMedia.id, EventMedia.created_at, EventMedia.expires_at)
            .join(Event, Event.id == EventMedia.event_id)
            .where(Event.org_id == org_id, EventMedia.id > last)
            .order_by(EventMedia.id)
            .limit(BATCH)
        )
        if source_id is not None:
            stmt = stmt.where(Event.source_id == source_id)
        rows = (await session.execute(stmt)).all()
        if not rows:
            break
        last = rows[-1][0]
        for media_id, created_at, expires_at in rows:
            target = (_aware(created_at) or datetime.now(UTC)) + timedelta(days=days)
            current = _aware(expires_at)
            if current is None or target < current:
                await session.execute(
                    sa.update(EventMedia).where(EventMedia.id == media_id).values(expires_at=target)
                )
                changed += 1
    # Connector clips follow the same promise.
    clip_stmt = sa.select(
        ConnectorClip.id, ConnectorClip.created_at, ConnectorClip.expires_at
    ).where(ConnectorClip.org_id == org_id)
    if source_id is not None:
        clip_stmt = clip_stmt.where(ConnectorClip.source_id == source_id)
    for clip_id, created_at, expires_at in (await session.execute(clip_stmt.limit(BATCH))).all():
        target = (_aware(created_at) or datetime.now(UTC)) + timedelta(days=days)
        current = _aware(expires_at)
        if current is None or target < current:
            await session.execute(
                sa.update(ConnectorClip)
                .where(ConnectorClip.id == clip_id)
                .values(expires_at=target)
            )
            changed += 1
    return changed


# ---------------------------------------------------------------- export


def _scrub(row: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in row.items():
        if any(marker in key for marker in _SECRET_MARKERS):
            continue
        out[key] = value.isoformat() if isinstance(value, datetime) else value
    return out


def _dump(model: type[Base], row: Any) -> dict[str, Any]:
    columns = {c.key: getattr(row, c.key) for c in sa.inspect(model).mapper.column_attrs}
    return _scrub(columns)


async def _rows(session: AsyncSession, model: Any, *where: Any) -> list[dict[str, Any]]:
    result = await session.execute(sa.select(model).where(*where).order_by(model.id))
    return [_dump(model, r) for r in result.scalars().all()]


async def build_config(session: AsyncSession, org_id: str) -> dict[str, Any]:
    sources = sa.select(CameraSource.id).where(CameraSource.org_id == org_id)
    triggers = sa.select(Trigger.id).where(Trigger.org_id == org_id)
    org = (
        await session.execute(sa.select(Organization).where(Organization.id == org_id))
    ).scalar_one()
    return {
        "organization": _dump(Organization, org),
        "users": await _rows(session, User, User.org_id == org_id),
        "cameras": await _rows(session, CameraSource, CameraSource.org_id == org_id),
        "zones": await _rows(session, Zone, Zone.source_id.in_(sources)),
        "triggers": await _rows(session, Trigger, Trigger.org_id == org_id),
        "triggerActions": await _rows(
            session, TriggerAction, TriggerAction.trigger_id.in_(triggers)
        ),
        "devices": await _rows(session, Device, Device.org_id == org_id),
        "privacyMasks": await _rows(session, PrivacyMask, PrivacyMask.org_id == org_id),
        "cameraThresholds": await _rows(session, CameraThreshold, CameraThreshold.org_id == org_id),
        "cameraThresholdHistory": await _rows(
            session, CameraThresholdHistory, CameraThresholdHistory.org_id == org_id
        ),
        "fewshotExamples": await _rows(session, FewshotExample, FewshotExample.org_id == org_id),
        "nlDrafts": await _rows(session, NlDraft, NlDraft.org_id == org_id),
        "eventEmbeddings": await _rows(session, EventEmbedding, EventEmbedding.org_id == org_id),
        "evalSets": await _rows(session, EvalSet, EvalSet.org_id == org_id),
        "evalItems": await _rows(session, EvalItem, EvalItem.org_id == org_id),
        "evalRuns": await _rows(session, EvalRun, EvalRun.org_id == org_id),
        "customDetectors": await _rows(session, CustomDetector, CustomDetector.org_id == org_id),
        "detectorExamples": await _rows(session, DetectorExample, DetectorExample.org_id == org_id),
        "incidents": await _rows(session, Incident, Incident.org_id == org_id),
        "incidentEvents": await _rows(session, IncidentEvent, IncidentEvent.org_id == org_id),
        "monitoringIntegrations": await _rows(
            session, MonitoringIntegration, MonitoringIntegration.org_id == org_id
        ),
        "monitoringForwards": await _rows(
            session, MonitoringForward, MonitoringForward.org_id == org_id
        ),
        "apiKeys": await _rows(session, PublicApiKey, PublicApiKey.org_id == org_id),
        "webhookEndpoints": await _rows(session, WebhookEndpoint, WebhookEndpoint.org_id == org_id),
        "connectorDiscoveries": await _rows(
            session, ConnectorDiscovery, ConnectorDiscovery.org_id == org_id
        ),
    }


async def create_export(session: AsyncSession, org_id: str, user_id: str | None) -> DataExport:
    export = DataExport(org_id=org_id, requested_by_id=user_id, status="pending")
    session.add(export)
    await session.flush()
    return export


async def run_export(export_id: str, storage: StorageLike) -> None:
    """Build the package for one export. Safe to call again after a crash (restarts the job)."""
    settings = get_settings()
    async with session_scope() as session:
        export = await session.get(DataExport, export_id)
        if export is None:
            return
        org_id = export.org_id
        export.status = "running"
        export.started_at = datetime.now(UTC)
    try:
        counts: dict[str, Any] = {}
        key = f"{org_id}/exports/{export_id}.zip"
        with tempfile.SpooledTemporaryFile(max_size=64 * 1024 * 1024) as spool:
            with zipfile.ZipFile(spool, "w", zipfile.ZIP_DEFLATED) as archive:
                async with session_scope() as session:
                    config = await build_config(session, org_id)
                archive.writestr("config.json", json.dumps(config, indent=2, default=str))
                counts["users"] = len(config["users"])
                counts["cameras"] = len(config["cameras"])

                manifest: list[dict[str, Any]] = []
                events = io.StringIO()
                event_count = 0
                last = ""
                while True:
                    async with session_scope() as session:
                        page = (
                            (
                                await session.execute(
                                    sa.select(Event)
                                    .where(Event.org_id == org_id, Event.id > last)
                                    .order_by(Event.id)
                                    .limit(BATCH)
                                )
                            )
                            .scalars()
                            .all()
                        )
                        if not page:
                            break
                        last = page[-1].id
                        for ev in page:
                            events.write(json.dumps(_dump(Event, ev), default=str) + "\n")
                        event_count += len(page)
                        ids = [e.id for e in page]
                        media = (
                            (
                                await session.execute(
                                    sa.select(EventMedia).where(EventMedia.event_id.in_(ids))
                                )
                            )
                            .scalars()
                            .all()
                        )
                        for m in media:
                            manifest.append(
                                {
                                    "mediaId": m.id,
                                    "eventId": m.event_id,
                                    "kind": m.kind.value,
                                    "key": m.storage_key,
                                    "mimeType": m.mime_type,
                                    "sizeBytes": m.size_bytes,
                                    "included": False,
                                }
                            )
                archive.writestr("events.jsonl", events.getvalue())
                counts["events"] = event_count

                budget = settings.EXPORT_MAX_MEDIA_BYTES
                copied = 0
                for entry in manifest:
                    if not entry["key"]:
                        continue
                    size = int(entry["sizeBytes"] or 0)
                    if size and size > budget:
                        continue
                    try:
                        data = await storage.get_bytes(entry["key"])
                    except Exception as exc:  # noqa: BLE001 - one missing object must not fail the job
                        log.warning(
                            "export %s: could not read %s: %s", export_id, entry["key"], exc
                        )
                        continue
                    if len(data) > budget:
                        continue
                    budget -= len(data)
                    archive.writestr(f"media/{entry['mediaId']}", data)
                    entry["included"] = True
                    entry["path"] = f"media/{entry['mediaId']}"
                    copied += 1
                counts["media"] = len(manifest)
                counts["mediaIncluded"] = copied

                clip_manifest: list[dict[str, Any]] = []
                last_clip = ""
                while True:
                    async with session_scope() as session:
                        clips = (
                            (
                                await session.execute(
                                    sa.select(ConnectorClip)
                                    .where(
                                        ConnectorClip.org_id == org_id, ConnectorClip.id > last_clip
                                    )
                                    .order_by(ConnectorClip.id)
                                    .limit(BATCH)
                                )
                            )
                            .scalars()
                            .all()
                        )
                    if not clips:
                        break
                    last_clip = clips[-1].id
                    for clip in clips:
                        entry = _dump(ConnectorClip, clip)
                        entry["included"] = False
                        size = int(clip.size_bytes or 0)
                        if size <= budget:
                            try:
                                data = await storage.get_bytes(clip.storage_key)
                            except Exception as exc:  # noqa: BLE001
                                log.warning("export %s: could not read clip: %s", export_id, exc)
                            else:
                                if len(data) <= budget:
                                    budget -= len(data)
                                    archive.writestr(f"clips/{clip.id}.mp4", data)
                                    entry["included"] = True
                                    entry["path"] = f"clips/{clip.id}.mp4"
                        clip_manifest.append(entry)
                counts["clips"] = len(clip_manifest)
                archive.writestr("clips_manifest.json", json.dumps(clip_manifest, indent=2))
                archive.writestr("media_manifest.json", json.dumps(manifest, indent=2))
            size_bytes = spool.tell()
            spool.seek(0)
            await storage.put_file(key, spool, "application/zip")
        async with session_scope() as session:
            export = await session.get(DataExport, export_id)
            if export is not None:
                now = datetime.now(UTC)
                export.status = "ready"
                export.storage_key = key
                export.size_bytes = size_bytes
                export.counts = counts
                export.completed_at = now
                export.expires_at = now + timedelta(hours=settings.EXPORT_PACKAGE_TTL_HOURS)
    except Exception as exc:  # noqa: BLE001
        log.error("export %s failed: %s", export_id, exc)
        async with session_scope() as session:
            export = await session.get(DataExport, export_id)
            if export is not None:
                export.status = "failed"
                export.error = f"{type(exc).__name__}"[:300]


async def process_exports(storage: StorageLike, *, now: datetime | None = None) -> int:
    """Run pending exports; restart ones stuck in ``running`` past the stale window."""
    when = now or datetime.now(UTC)
    async with session_scope() as session:
        await session.execute(
            sa.update(DataExport)
            .where(DataExport.status == "running", DataExport.started_at < when - STALE_RUNNING)
            .values(status="pending")
        )
        ids = list(
            (
                await session.execute(
                    sa.select(DataExport.id)
                    .where(DataExport.status == "pending")
                    .order_by(DataExport.created_at)
                    .limit(5)
                )
            )
            .scalars()
            .all()
        )
    ran = 0
    for export_id in ids:
        async with session_scope() as session:
            claim = await session.execute(
                sa.update(DataExport)
                .where(DataExport.id == export_id, DataExport.status == "pending")
                .values(status="running", started_at=when)
            )
            if rowcount(claim) != 1:
                continue
        await run_export(export_id, storage)
        ran += 1
    return ran


async def expire_exports(storage: StorageLike, *, now: datetime | None = None) -> int:
    """Delete packages past their lifetime (objects first, then mark the row)."""
    when = now or datetime.now(UTC)
    async with session_scope() as session:
        rows = (
            await session.execute(
                sa.select(DataExport.id, DataExport.storage_key)
                .where(DataExport.status == "ready", DataExport.expires_at < when)
                .limit(BATCH)
            )
        ).all()
    if not rows:
        return 0
    await storage.delete_objects([k for _, k in rows if k])
    async with session_scope() as session:
        await session.execute(
            sa.update(DataExport)
            .where(DataExport.id.in_([i for i, _ in rows]))
            .values(status="expired", storage_key=None)
        )
    return len(rows)


async def download_url(storage: StorageLike, export: DataExport) -> tuple[str, datetime]:
    ttl = get_settings().EXPORT_URL_TTL_SECONDS
    url = await storage.signed_get_url(export.storage_key or "", ttl)
    return url, datetime.now(UTC) + timedelta(seconds=ttl)


# ---------------------------------------------------------------- deletion


def _deletion_tables() -> list[sa.Table]:
    """Tables holding ``org_id``, children before parents, minus what must survive."""
    keep = {"organizations", "audit_logs", "deletion_requests"}
    return [
        t for t in reversed(Base.metadata.sorted_tables) if "org_id" in t.c and t.name not in keep
    ]


async def _delete_in_batches(
    session_factory: Callable[[], Any], table: sa.Table, org_id: str
) -> int:
    pk = list(table.primary_key.columns)
    total = 0
    if len(pk) != 1:
        async with session_factory() as session:
            result = await session.execute(sa.delete(table).where(table.c.org_id == org_id))
            return rowcount(result)
    while True:
        async with session_factory() as session:
            ids = list(
                (
                    await session.execute(
                        sa.select(pk[0]).where(table.c.org_id == org_id).limit(BATCH)
                    )
                )
                .scalars()
                .all()
            )
            if not ids:
                return total
            await session.execute(sa.delete(table).where(pk[0].in_(ids)))
            total += len(ids)


async def request_deletion(
    session: AsyncSession, org_id: str, user_id: str, *, now: datetime | None = None
) -> DeletionRequest:
    when = now or datetime.now(UTC)
    request = DeletionRequest(
        org_id=org_id,
        requested_by_id=user_id,
        status="scheduled",
        scheduled_for=when + timedelta(days=get_settings().DELETION_GRACE_DAYS),
    )
    session.add(request)
    await session.flush()
    return request


async def pending_deletion(session: AsyncSession, org_id: str) -> DeletionRequest | None:
    return (
        await session.execute(
            sa.select(DeletionRequest)
            .where(DeletionRequest.org_id == org_id, DeletionRequest.status == "scheduled")
            .limit(1)
        )
    ).scalar_one_or_none()


async def execute_deletion(
    request_id: str, storage: StorageLike, email: EmailSender | None = None
) -> str:
    """Hard delete one organisation. Returns ``completed``, ``held`` or ``skipped``."""
    async with session_scope() as session:
        request = await session.get(DeletionRequest, request_id)
        if request is None or request.status != "scheduled":
            return "skipped"
        org_id = request.org_id
        if await active_hold(session, org_id) is not None:
            return "held"
        claim = await session.execute(
            sa.update(DeletionRequest)
            .where(DeletionRequest.id == request_id, DeletionRequest.status == "scheduled")
            .values(status="running")
        )
        if rowcount(claim) != 1:
            return "skipped"
        requester_email = (
            await session.execute(sa.select(User.email).where(User.id == request.requested_by_id))
        ).scalar_one_or_none()

    counts: dict[str, int] = {}
    try:
        objects = 0
        # Objects first, then the rows that point at them: a crash leaves rows that the next
        # run still finds, never orphaned objects with no pointer.
        while True:
            async with session_scope() as session:
                rows = (
                    await session.execute(
                        sa.select(EventMedia.id, EventMedia.storage_key)
                        .join(Event, Event.id == EventMedia.event_id)
                        .where(Event.org_id == org_id)
                        .limit(BATCH)
                    )
                ).all()
                if not rows:
                    break
                keys = [k for _, k in rows if k]
                if keys:
                    removed = await storage.delete_objects(keys)
                    if removed < len(keys):
                        raise RuntimeError("object store did not confirm every delete")
                    objects += removed
                await session.execute(
                    sa.delete(EventMedia).where(EventMedia.id.in_([i for i, _ in rows]))
                )
                counts["event_media"] = counts.get("event_media", 0) + len(rows)
        while True:
            async with session_scope() as session:
                clip_rows = (
                    await session.execute(
                        sa.select(ConnectorClip.id, ConnectorClip.storage_key)
                        .where(ConnectorClip.org_id == org_id)
                        .limit(BATCH)
                    )
                ).all()
                if not clip_rows:
                    break
                clip_keys = [k for _, k in clip_rows if k]
                if clip_keys:
                    removed = await storage.delete_objects(clip_keys)
                    if removed < len(clip_keys):
                        raise RuntimeError("object store did not confirm every delete")
                    objects += removed
                await session.execute(
                    sa.delete(ConnectorClip).where(ConnectorClip.id.in_([i for i, _ in clip_rows]))
                )
                counts["connector_clips"] = counts.get("connector_clips", 0) + len(clip_rows)
        async with session_scope() as session:
            export_keys = [
                k
                for k in (
                    await session.execute(
                        sa.select(DataExport.storage_key).where(
                            DataExport.org_id == org_id, DataExport.storage_key.is_not(None)
                        )
                    )
                )
                .scalars()
                .all()
                if k
            ]
        if export_keys:
            objects += await storage.delete_objects(export_keys)

        for table in _deletion_tables():
            deleted = await _delete_in_batches(session_scope, table, org_id)
            if deleted:
                counts[table.name] = counts.get(table.name, 0) + deleted

        # Audit rows carry IP addresses and user agents, so they go too. One tombstone with an
        # opaque id and counts stays.
        audit_deleted = 0
        while True:
            async with session_scope() as session:
                ids = list(
                    (
                        await session.execute(
                            sa.select(AuditLog.id).where(AuditLog.org_id == org_id).limit(BATCH)
                        )
                    )
                    .scalars()
                    .all()
                )
                if not ids:
                    break
                await session.execute(sa.delete(AuditLog).where(AuditLog.id.in_(ids)))
                audit_deleted += len(ids)
        counts["audit_logs"] = audit_deleted

        async with session_scope() as session:
            result = await session.execute(sa.delete(Organization).where(Organization.id == org_id))
            counts["organizations"] = rowcount(result)
            now = datetime.now(UTC)
            receipt = {
                "receiptId": request_id,
                "organizationId": org_id,
                "deletedAt": now.isoformat(),
                "rowsDeleted": counts,
                "objectsDeleted": objects,
            }
            session.add(
                AuditLog(
                    org_id=None,
                    actor_id=None,
                    action="tenant.deleted",
                    target_type="organization",
                    target_id=org_id,
                    metadata_json={"receiptId": request_id},
                )
            )
            await session.execute(
                sa.update(DeletionRequest)
                .where(DeletionRequest.id == request_id)
                .values(status="completed", completed_at=now, receipt=receipt)
            )
    except Exception as exc:  # noqa: BLE001
        log.error("deletion %s failed, will retry: %s", request_id, exc)
        async with session_scope() as session:
            await session.execute(
                sa.update(DeletionRequest)
                .where(DeletionRequest.id == request_id)
                .values(status="scheduled")
            )
        return "skipped"

    if email is not None and requester_email:
        await send_safely(
            email,
            OutboundEmail(
                to=requester_email,
                subject="VisionPilot: your organisation has been deleted",
                text=(
                    "Your organisation and its data were permanently deleted.\n"
                    f"Receipt: {request_id}\nObjects removed: {objects}\n"
                    "Keep this message as your record of deletion."
                ),
            ),
        )
    return "completed"


async def process_deletions(
    storage: StorageLike, email: EmailSender | None = None, *, now: datetime | None = None
) -> int:
    when = now or datetime.now(UTC)
    async with session_scope() as session:
        ids = list(
            (
                await session.execute(
                    sa.select(DeletionRequest.id)
                    .where(
                        DeletionRequest.status == "scheduled", DeletionRequest.scheduled_for <= when
                    )
                    .order_by(DeletionRequest.scheduled_for)
                    .limit(5)
                )
            )
            .scalars()
            .all()
        )
    done = 0
    for request_id in ids:
        if await execute_deletion(request_id, storage, email) == "completed":
            done += 1
    return done


__all__ = [
    "RetentionError",
    "active_hold",
    "build_config",
    "create_export",
    "download_url",
    "execute_deletion",
    "expire_exports",
    "held_orgs_subquery",
    "media_days_for",
    "pending_deletion",
    "process_deletions",
    "process_exports",
    "request_deletion",
    "retention_bounds",
    "run_export",
    "set_camera_retention",
    "set_org_retention",
    "shorten_media_expiry",
]
