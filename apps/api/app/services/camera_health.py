"""Camera offline and tamper alerts.

Ingest sends a health report about every 30 seconds for each camera that is producing frames
(``CameraHealthReport``). The report carries the newest frame time and any tamper findings that
held for the confirmation window. This module turns them into rows and notifications:

* The report handler records ``last_frame_at`` (connector sources already do this through the
  connector frame route) and opens or closes tamper alerts.
* The offline sweep marks cameras with no frame within ``CAMERA_OFFLINE_SECONDS`` as OFFLINE
  and alerts once per outage. The next sweep after frames return closes the outage.

State changes (``offline_alerted_at``, ``tamper_active``) are recorded for the offline sweep
whatever the flag says, so one disabled tenant can never fill the sweep batch and starve the
others. An alert row and a notification are only created while the flag is on for the
organisation. Turning a flag on does not alert for an outage that began before.

Alert rows are separate from detection ``events`` on purpose: an event belongs to a trigger and a
preset, and a camera that went dark has neither.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from visionpilot_core.contracts import CameraHealthReport
from visionpilot_core.enums import AlertSeverity, CameraAlertKind, SourceKind, SourceStatus

from ..config import get_settings
from ..models import CameraAlert, CameraSource
from . import oncall
from .camera_sources import flag_on
from .flags import FlagService
from .notifications import AlertMessage, Dispatcher

log = logging.getLogger(__name__)

OFFLINE_FLAG = "feature.camera_offline_alerts"
TAMPER_FLAG = "feature.tamper_alerts"
SWEEP_BATCH = 200

_TAMPER_KINDS = {"BLOCKED_LENS": CameraAlertKind.BLOCKED_LENS, "MOVED": CameraAlertKind.MOVED}


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


class CameraHealthService:
    def __init__(self, dispatcher: Dispatcher, flags: FlagService) -> None:
        self.dispatcher = dispatcher
        self.flags = flags

    async def _on(self, session: AsyncSession, org_id: str, key: str) -> bool:
        return await flag_on(self.flags, session, org_id, None, key)

    async def _alert(
        self,
        session: AsyncSession,
        source: CameraSource,
        kind: CameraAlertKind,
        severity: AlertSeverity,
        summary: str,
        detail: dict[str, Any],
        now: datetime,
        *,
        resolved: bool = False,
    ) -> CameraAlert:
        row = CameraAlert(
            org_id=source.org_id,
            source_id=source.id,
            kind=kind,
            severity=severity,
            summary=summary[:300],
            detail=detail,
            resolved_at=now if resolved else None,
        )
        session.add(row)
        await session.flush()
        path = f"/cameras/{source.id}"
        try:
            schedule = None
            if severity is not AlertSeverity.INFO and await self._on(
                session, source.org_id, oncall.FLAG
            ):
                schedule = await oncall.default_schedule(session, source.org_id)
            if schedule is not None:
                await oncall.create_page(
                    session,
                    self.dispatcher,
                    schedule,
                    severity=severity,
                    title=summary[:200],
                    body=summary[:500],
                    path=path,
                    source_id=source.id,
                    now=now,
                )
            else:
                await self.dispatcher.notify_admins(
                    session,
                    source.org_id,
                    AlertMessage(severity, summary[:200], summary[:500], path),
                    now,
                )
        except Exception as exc:  # noqa: BLE001 - a notification fault must not lose the alert row
            log.error("alert %s saved but notifying failed: %s", row.id, exc)
        return row

    async def _close_open(
        self, session: AsyncSession, source_id: str, kinds: list[CameraAlertKind], now: datetime
    ) -> None:
        await session.execute(
            sa.update(CameraAlert)
            .where(
                CameraAlert.source_id == source_id,
                CameraAlert.kind.in_(kinds),
                CameraAlert.resolved_at.is_(None),
            )
            .values(resolved_at=now)
        )

    # ------------------------------------------------------------------ reports

    async def handle_report(
        self, session: AsyncSession, report: CameraHealthReport, now: datetime | None = None
    ) -> None:
        when = now or datetime.now(UTC)
        source = (
            await session.execute(
                sa.select(CameraSource).where(
                    CameraSource.id == report.source_id, CameraSource.org_id == report.org_id
                )
            )
        ).scalar_one_or_none()
        if source is None or source.status is SourceStatus.DISABLED:
            return

        frame_at = min(datetime.fromtimestamp(report.last_frame_at_ms / 1000, tz=UTC), when)
        known = _aware(source.last_frame_at) if source.last_frame_at else None
        if known is None or frame_at > known:
            source.last_frame_at = frame_at
        if source.status is not SourceStatus.ONLINE:
            source.status = SourceStatus.ONLINE
            source.failure_count = 0

        reported = {f.kind for f in report.tamper}
        active = set(source.tamper_active or [])
        if (reported or active) and await self._on(session, source.org_id, TAMPER_FLAG):
            by_kind = {f.kind: f for f in report.tamper}
            for kind in sorted(reported - active):
                finding = by_kind[kind]
                what = "lens looks blocked" if kind == "BLOCKED_LENS" else "view has moved"
                await self._alert(
                    session,
                    source,
                    _TAMPER_KINDS[kind],
                    AlertSeverity.CRITICAL,
                    f"Camera {source.name}: {what} ({finding.reason})",
                    {"reason": finding.reason, "metrics": finding.metrics},
                    when,
                )
            for kind in sorted(active - reported):
                await self._close_open(session, source.id, [_TAMPER_KINDS[kind]], when)
                await self._alert(
                    session,
                    source,
                    CameraAlertKind.TAMPER_CLEARED,
                    AlertSeverity.INFO,
                    f"Camera {source.name}: view looks normal again",
                    {"cleared": kind},
                    when,
                    resolved=True,
                )
            source.tamper_active = sorted(reported)
        await session.flush()

    # ------------------------------------------------------------------ offline sweep

    async def sweep_offline(
        self, session: AsyncSession, now: datetime | None = None, batch: int = SWEEP_BATCH
    ) -> tuple[int, int]:
        """Returns ``(went_offline, recovered)``."""
        when = now or datetime.now(UTC)
        cutoff = when - timedelta(seconds=get_settings().CAMERA_OFFLINE_SECONDS)
        stale = (
            (
                await session.execute(
                    sa.select(CameraSource)
                    .where(
                        CameraSource.last_frame_at.is_not(None),
                        CameraSource.last_frame_at < cutoff,
                        CameraSource.offline_alerted_at.is_(None),
                        CameraSource.status.not_in([SourceStatus.DISABLED]),
                        CameraSource.kind != SourceKind.BROWSER_CAMERA,
                    )
                    .order_by(CameraSource.last_frame_at.asc())
                    .limit(batch)
                )
            )
            .scalars()
            .all()
        )
        enabled: dict[str, bool] = {}
        for source in stale:
            source.offline_alerted_at = when
            source.status = SourceStatus.OFFLINE
            if source.org_id not in enabled:
                enabled[source.org_id] = await self._on(session, source.org_id, OFFLINE_FLAG)
            if not enabled[source.org_id]:
                continue
            last = _aware(source.last_frame_at) if source.last_frame_at else when
            minutes = max(1, int((when - last).total_seconds() // 60))
            await self._alert(
                session,
                source,
                CameraAlertKind.OFFLINE,
                AlertSeverity.WARNING,
                f"Camera {source.name} is offline: no frames for {minutes} min",
                {
                    "lastFrameAt": last.isoformat(),
                    "thresholdSeconds": get_settings().CAMERA_OFFLINE_SECONDS,
                },
                when,
            )

        back = (
            (
                await session.execute(
                    sa.select(CameraSource)
                    .where(
                        CameraSource.offline_alerted_at.is_not(None),
                        CameraSource.last_frame_at > CameraSource.offline_alerted_at,
                    )
                    .order_by(CameraSource.offline_alerted_at.asc())
                    .limit(batch)
                )
            )
            .scalars()
            .all()
        )
        for source in back:
            source.offline_alerted_at = None
            if source.status is SourceStatus.OFFLINE:
                source.status = SourceStatus.ONLINE
            if source.org_id not in enabled:
                enabled[source.org_id] = await self._on(session, source.org_id, OFFLINE_FLAG)
            if not enabled[source.org_id]:
                continue
            await self._close_open(session, source.id, [CameraAlertKind.OFFLINE], when)
            await self._alert(
                session,
                source,
                CameraAlertKind.RECOVERED,
                AlertSeverity.INFO,
                f"Camera {source.name} is back online",
                {},
                when,
                resolved=True,
            )
        await session.flush()
        return len(stale), len(back)
