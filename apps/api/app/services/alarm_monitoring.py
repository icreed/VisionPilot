"""Forward human-verified alerts to a licensed monitoring service (P6-06).

VisionPilot is not a monitoring center and does not dispatch anyone. It can pass an alert that a
person has already verified to a third party that holds the licence. Legal review of this
integration is outstanding (docs/COMPLIANCE.md). Rules:

* Only a verified event is forwarded. Verified means a member recorded a ``TRUE_POSITIVE``
  verdict on it, or acknowledged an action delivery for it, and nobody recorded a
  ``FALSE_POSITIVE``. The check runs when the forward is requested and again right before every
  send, so a verdict that changes in between cancels the forward.
* Every forward starts with an explicit human request (``confirm: true`` on the router). Nothing
  forwards by itself.
* One forward per (integration, event). A repeated request returns the existing record.
* The request goes out as a signed HTTPS POST through ``safefetch`` (SSRF guard, pinned IP, no
  redirects), the same path as outbound webhooks. Contact ID and SIA DCS text is carried inside
  the JSON body. The signing secret is sealed like other secrets and never returned or exported.
* Retries use the webhook backoff. A claim row update stops two replicas sending one forward.
* ``feature.alarm_monitoring`` (per organisation) and ``kill.alarm_forwarding`` (global, read
  uncached) must both allow it at send time, otherwise pending forwards are cancelled.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from visionpilot_core.alarm_formats import (
    CID_EVENT_CODES,
    SIA_EVENT_CODES,
    AlarmFormatError,
    contact_id_message,
    sia_dcs_frame,
)
from visionpilot_core.devices.adapters import HttpRequest, UnsafeTarget
from visionpilot_core.enums import EventStatus, FeedbackVerdict
from visionpilot_core.fewshot import sanitize_text

from ..config import get_settings
from ..db import rowcount, session_scope
from ..models import (
    ActionDelivery,
    CameraSource,
    Event,
    Feedback,
    MonitoringForward,
    MonitoringIntegration,
    Organization,
)
from . import audit, webhooks
from .flags import EvalContext, FlagService

log = logging.getLogger(__name__)

FLAG = "feature.alarm_monitoring"
KILL_FLAG = "kill.alarm_forwarding"
FORMATS = ("json", "contact_id", "sia_dcs")
MAX_INTEGRATIONS = 3
EVENT_TYPE = "alarm.verified"
CLAIM_SECONDS = 120
BATCH = 50
#: An integration is switched off after this many failed forwards in a row.
DISABLE_AFTER_FAILURES = 20
#: Forward requests per organisation per hour. Enforced by the router with the rate limiter.
FORWARDS_PER_HOUR = 30

Sender = Callable[..., Awaitable[Any]]
Gate = Callable[[AsyncSession, str], Awaitable[bool]]


class AlarmError(ValueError):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


# ---------------------------------------------------------------- gating


async def allowed(flags: FlagService, session: AsyncSession, org_id: str) -> bool:
    """Both the organisation flag and the global kill switch, the latter read uncached."""
    plan = (
        await session.execute(sa.select(Organization.plan).where(Organization.id == org_id))
    ).scalar_one_or_none()
    ctx = EvalContext(org_id=org_id, plan=plan)
    if not await flags.is_enabled(session, FLAG, ctx):
        return False
    return await flags.is_enabled_uncached(session, KILL_FLAG, ctx)


def make_gate(flags: FlagService) -> Gate:
    async def gate(session: AsyncSession, org_id: str) -> bool:
        return await allowed(flags, session, org_id)

    return gate


# ---------------------------------------------------------------- verification


async def verification(session: AsyncSession, org_id: str, event_id: str) -> str | None:
    """How a person verified the event: ``feedback`` or ``acknowledgement``, else ``None``."""
    event = (
        await session.execute(
            sa.select(Event.id, Event.status).where(Event.id == event_id, Event.org_id == org_id)
        )
    ).first()
    if event is None or event.status == EventStatus.DISMISSED:
        return None
    verdicts = set(
        (await session.execute(sa.select(Feedback.verdict).where(Feedback.event_id == event_id)))
        .scalars()
        .all()
    )
    if FeedbackVerdict.FALSE_POSITIVE in verdicts:
        return None
    if FeedbackVerdict.TRUE_POSITIVE in verdicts:
        return "feedback"
    acked = (
        await session.execute(
            sa.select(sa.func.count(ActionDelivery.id)).where(
                ActionDelivery.event_id == event_id, ActionDelivery.acked_at.is_not(None)
            )
        )
    ).scalar_one()
    return "acknowledgement" if acked else None


# ---------------------------------------------------------------- integrations


def check_account(fmt: str, account: str) -> str:
    value = account.strip().upper()
    try:
        if fmt == "contact_id":
            contact_id_message(value, CID_EVENT_CODES["general_alarm"])
        elif fmt == "sia_dcs":
            sia_dcs_frame(value, SIA_EVENT_CODES["general_alarm"])
        elif not value.isalnum() or len(value) > 16:
            raise AlarmFormatError("Account must be 1 to 16 letters or digits")
    except AlarmFormatError as exc:
        raise AlarmError(422, str(exc)) from None
    return value


async def get_integration(
    session: AsyncSession, org_id: str, integration_id: str
) -> MonitoringIntegration:
    row = (
        await session.execute(
            sa.select(MonitoringIntegration).where(
                MonitoringIntegration.id == integration_id, MonitoringIntegration.org_id == org_id
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise AlarmError(404, "Integration not found")
    return row


# ---------------------------------------------------------------- forwarding


def _sequence(forward_id: str) -> int:
    return (sum(forward_id.encode()) % 9999) + 1


def build_payload(
    integration: MonitoringIntegration,
    forward_id: str,
    event: Event,
    camera_name: str,
    incident_id: str | None,
    verified_via: str,
) -> dict[str, Any]:
    """The body ``data`` for one forward. All free text is sanitised to one printable line."""
    at = _aware(event.detected_at) or datetime.now(UTC)
    data: dict[str, Any] = {
        "format": integration.format,
        "account": integration.account,
        "eventId": event.id,
        "incidentId": incident_id,
        "occurredAt": at.isoformat(),
        "camera": sanitize_text(camera_name, 80),
        "description": sanitize_text(event.summary, 300),
        "verifiedVia": verified_via,
        "suggestion": False,
    }
    if integration.format == "contact_id":
        data["message"] = contact_id_message(integration.account, CID_EVENT_CODES["general_alarm"])
    elif integration.format == "sia_dcs":
        data["message"] = sia_dcs_frame(
            integration.account,
            SIA_EVENT_CODES["general_alarm"],
            sequence=_sequence(forward_id),
            at=at,
        ).decode("ascii")
    return data


async def request_forward(
    session: AsyncSession,
    org_id: str,
    user_id: str,
    integration: MonitoringIntegration,
    event_id: str,
    incident_id: str | None,
    *,
    flags: FlagService,
) -> tuple[MonitoringForward, bool]:
    """Queue a forward of a verified event. Returns ``(row, created)``.

    A second request for the same (integration, event) returns the existing row unless it
    failed or was cancelled, in which case a person asking again re-queues it.
    """
    if not integration.enabled:
        raise AlarmError(409, "This integration is switched off")
    if not await allowed(flags, session, org_id):
        raise AlarmError(409, "Forwarding to monitoring services is switched off")
    event = (await session.execute(select_event(org_id, event_id))).first()
    if event is None:
        raise AlarmError(404, "Event not found")
    via = await verification(session, org_id, event_id)
    if via is None:
        raise AlarmError(
            409,
            "Only a verified alert can be forwarded. Mark the event as a true positive or "
            "acknowledge its notification first.",
        )
    existing = (
        await session.execute(
            sa.select(MonitoringForward).where(
                MonitoringForward.integration_id == integration.id,
                MonitoringForward.event_id == event_id,
            )
        )
    ).scalar_one_or_none()
    now = datetime.now(UTC)
    if existing is not None:
        if existing.status in ("pending", "delivered"):
            return existing, False
        existing.status = "pending"
        existing.attempts = 0
        existing.next_attempt_at = now
        existing.last_error = None
        existing.requested_by = user_id
        existing.verified_via = via
        existing.payload = build_payload(
            integration, existing.id, event[0], event[1], incident_id, via
        )
        await session.flush()
        await _audit(session, "alarm_forward.requeued", existing, user_id)
        return existing, True
    row = MonitoringForward(
        org_id=org_id,
        integration_id=integration.id,
        event_id=event_id,
        incident_id=incident_id,
        status="pending",
        verified_via=via,
        requested_by=user_id,
        next_attempt_at=now,
        payload={},
    )
    session.add(row)
    await session.flush()
    row.payload = build_payload(integration, row.id, event[0], event[1], incident_id, via)
    await session.flush()
    await _audit(session, "alarm_forward.requested", row, user_id)
    return row, True


def select_event(org_id: str, event_id: str) -> sa.Select:
    return (
        sa.select(Event, CameraSource.name)
        .join(CameraSource, CameraSource.id == Event.source_id)
        .where(Event.id == event_id, Event.org_id == org_id)
    )


async def _audit(
    session: AsyncSession, action: str, row: MonitoringForward, actor: str | None
) -> None:
    await audit.record(
        session,
        action=action,
        target_type="monitoring_forward",
        target_id=row.id,
        org_id=row.org_id,
        actor_id=actor,
        metadata={
            "integrationId": row.integration_id,
            "eventId": row.event_id,
            "verifiedVia": row.verified_via,
            "attempts": row.attempts,
        },
    )


def _body(row: MonitoringForward) -> bytes:
    return json.dumps(
        {
            "id": row.id,
            "type": EVENT_TYPE,
            "createdAt": row.created_at.isoformat(),
            "data": row.payload,
        },
        separators=(",", ":"),
        sort_keys=True,
    ).encode()


async def deliver_due(sender: Sender, gate: Gate, *, now: datetime | None = None) -> int:
    """Attempt every due forward once. Returns how many were attempted or cancelled."""
    when = now or datetime.now(UTC)
    async with session_scope() as session:
        due = list(
            (
                await session.execute(
                    sa.select(MonitoringForward.id)
                    .where(
                        MonitoringForward.status == "pending",
                        MonitoringForward.next_attempt_at <= when,
                    )
                    .order_by(MonitoringForward.next_attempt_at)
                    .limit(BATCH)
                )
            )
            .scalars()
            .all()
        )
    sem = asyncio.Semaphore(5)

    async def one(forward_id: str) -> bool:
        async with sem:
            async with session_scope() as session:
                claimed = await session.execute(
                    sa.update(MonitoringForward)
                    .where(
                        MonitoringForward.id == forward_id,
                        MonitoringForward.status == "pending",
                        MonitoringForward.next_attempt_at <= when,
                    )
                    .values(next_attempt_at=when + timedelta(seconds=CLAIM_SECONDS))
                )
                if rowcount(claimed) != 1:
                    return False
            async with session_scope() as session:
                await _attempt(session, forward_id, sender, gate, when)
            return True

    results = await asyncio.gather(*(one(i) for i in due))
    return sum(1 for r in results if r)


def _cancel(row: MonitoringForward, reason: str) -> None:
    row.status = "cancelled"
    row.last_error = reason
    row.next_attempt_at = None


async def _attempt(
    session: AsyncSession, forward_id: str, sender: Sender, gate: Gate, now: datetime
) -> None:
    row = await session.get(MonitoringForward, forward_id)
    if row is None or row.status != "pending":
        return
    settings = get_settings()
    integration = await session.get(MonitoringIntegration, row.integration_id)
    if integration is None or not integration.enabled:
        _cancel(row, "integration switched off or removed")
        await _audit(session, "alarm_forward.cancelled", row, None)
        return
    if not await gate(session, row.org_id):
        _cancel(row, "forwarding switched off")
        await _audit(session, "alarm_forward.cancelled", row, None)
        return
    if await verification(session, row.org_id, row.event_id) is None:
        _cancel(row, "event is no longer verified")
        await _audit(session, "alarm_forward.cancelled", row, None)
        return

    row.attempts += 1
    body = _body(row)
    error: str | None = None
    status_code: int | None = None
    try:
        header = webhooks.signature_header(
            [webhooks.decrypt_secret(integration.secret_encrypted)], int(now.timestamp()), body
        )
        response = await sender(
            HttpRequest(
                method="POST",
                url=integration.url,
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": "VisionPilot-Alarm/1",
                    webhooks.SIGNATURE_HEADER: header,
                    webhooks.EVENT_HEADER: EVENT_TYPE,
                    # The receiver can dedupe on this id across retries.
                    webhooks.DELIVERY_HEADER: row.id,
                },
                body=body,
            ),
            timeout_s=settings.WEBHOOK_TIMEOUT_SECONDS,
        )
        status_code = response.status
        if not 200 <= response.status < 300:
            error = f"HTTP {response.status}"
    except UnsafeTarget as exc:
        error = f"blocked target: {exc}"[:300]
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"[:300]

    row.last_status_code = status_code
    if error is None:
        row.status = "delivered"
        row.delivered_at = now
        row.last_error = None
        row.next_attempt_at = None
        integration.consecutive_failures = 0
        await _audit(session, "alarm_forward.delivered", row, None)
        return

    row.last_error = error
    final = (
        error.startswith("blocked target") or row.attempts >= settings.ALARM_FORWARD_MAX_ATTEMPTS
    )
    if final:
        row.status = "failed"
        row.next_attempt_at = None
        integration.consecutive_failures += 1
        if integration.consecutive_failures >= DISABLE_AFTER_FAILURES:
            integration.enabled = False
            integration.disabled_reason = "Too many failed forwards in a row"
        await _audit(session, "alarm_forward.failed", row, None)
    else:
        row.next_attempt_at = now + timedelta(seconds=webhooks.backoff_seconds(row.attempts))


async def prune_forwards(session: AsyncSession, *, now: datetime | None = None) -> int:
    """Delete finished forward records past retention for organisations not on hold."""
    from . import compliance

    cutoff = (now or datetime.now(UTC)) - timedelta(
        days=get_settings().ALARM_FORWARD_RETENTION_DAYS
    )
    result = await session.execute(
        sa.delete(MonitoringForward).where(
            MonitoringForward.created_at < cutoff,
            MonitoringForward.status != "pending",
            MonitoringForward.org_id.not_in(compliance.held_orgs_subquery()),
        )
    )
    return int(getattr(result, "rowcount", 0) or 0)
