"""Alert dispatcher: per-user channel preferences and quiet hours.

Two entry points share one decision function, :func:`decide`:

* :meth:`Dispatcher.notify_user` sends a system alert (camera offline, tamper, on-call page)
  over the channels the user chose for that severity.
* :class:`DeliveryGate` is called by the action orchestrator before it sends a trigger
  delivery whose target belongs to a user (their email, phone or push id). It can let the
  delivery through, hold it until quiet hours end, turn it into a push, or suppress it.

Quiet hours apply to non-critical alerts. A critical alert ignores them when the user allows
that (``critical_bypass``, on by default). Held alerts wait in ``held_notifications`` and a
sweep releases them in batches once the quiet window ends, so nothing is sent at 3am and nothing
is lost.

Both features are flag gated per organisation (``feature.channel_prefs``,
``feature.quiet_hours``). With a flag off its rules are ignored and the defaults apply.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Protocol
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from visionpilot_core.actions import ActionContext, SmsActionHandler, VoiceActionHandler, is_dry_run
from visionpilot_core.actions.sms import SmsConfig
from visionpilot_core.actions.voice import VoiceConfig
from visionpilot_core.enums import (
    ActionType,
    AlertSeverity,
    HeldStatus,
    NotificationChannel,
    PresetCategory,
    UserRole,
)
from visionpilot_core.presets import get_preset

from ..config import get_settings
from ..db import rowcount
from ..models import HeldNotification, NotificationPrefs, Organization, User
from .email import EmailSender, OutboundEmail, send_safely
from .flags import EvalContext, FlagService

log = logging.getLogger(__name__)

FLAG_CHANNEL_PREFS = "feature.channel_prefs"
FLAG_QUIET_HOURS = "feature.quiet_hours"

QUIET_MODES = ("HOLD", "PUSH")

#: Used when a user has not chosen. Voice is opt-in because it needs recorded consent.
DEFAULT_CHANNELS: dict[AlertSeverity, tuple[NotificationChannel, ...]] = {
    AlertSeverity.INFO: (NotificationChannel.PUSH,),
    AlertSeverity.WARNING: (NotificationChannel.PUSH, NotificationChannel.EMAIL),
    AlertSeverity.CRITICAL: (
        NotificationChannel.PUSH,
        NotificationChannel.SMS,
        NotificationChannel.EMAIL,
    ),
}

#: Most admins one system alert fans out to. A runaway org cannot stall a worker.
MAX_ADMIN_FANOUT = 50
RELEASE_BATCH = 200

_ACTION_CHANNEL = {
    ActionType.EMAIL: NotificationChannel.EMAIL,
    ActionType.SMS: NotificationChannel.SMS,
    ActionType.VOICE: NotificationChannel.VOICE,
    ActionType.PUSH: NotificationChannel.PUSH,
}


# ---------------------------------------------------------------- preferences and decisions


@dataclass(frozen=True, slots=True)
class PrefsView:
    quiet_enabled: bool = False
    quiet_start: str = "22:00"
    quiet_end: str = "07:00"
    quiet_tz: str = "UTC"
    critical_bypass: bool = True
    quiet_mode: str = "HOLD"
    channels: Mapping[str, list[str]] | None = None


DEFAULT_PREFS = PrefsView()


def prefs_from_row(row: NotificationPrefs | None) -> PrefsView:
    if row is None:
        return DEFAULT_PREFS
    return PrefsView(
        quiet_enabled=row.quiet_enabled,
        quiet_start=row.quiet_start,
        quiet_end=row.quiet_end,
        quiet_tz=row.quiet_tz,
        critical_bypass=row.critical_bypass,
        quiet_mode=row.quiet_mode if row.quiet_mode in QUIET_MODES else "HOLD",
        channels=dict(row.channels or {}),
    )


def channels_for(prefs: PrefsView, severity: AlertSeverity) -> tuple[NotificationChannel, ...]:
    """The user's channels for ``severity``, or the defaults when they have not chosen."""
    chosen = (prefs.channels or {}).get(severity.value)
    if chosen is None:
        return DEFAULT_CHANNELS[severity]
    valid: list[NotificationChannel] = []
    for name in chosen:
        try:
            channel = NotificationChannel(name)
        except ValueError:
            continue
        if channel not in valid:
            valid.append(channel)
    return tuple(valid)


def _minutes(value: str) -> int | None:
    try:
        hours, minutes = value.split(":")
        h, m = int(hours), int(minutes)
    except ValueError:
        return None
    return h * 60 + m if 0 <= h <= 23 and 0 <= m <= 59 else None


def valid_hhmm(value: str) -> bool:
    return len(value) == 5 and _minutes(value) is not None


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def quiet_window_end(prefs: PrefsView, now: datetime) -> datetime | None:
    """When the current quiet window ends (UTC), or ``None`` if ``now`` is not inside one."""
    if not prefs.quiet_enabled:
        return None
    start, end = _minutes(prefs.quiet_start), _minutes(prefs.quiet_end)
    if start is None or end is None or start == end:
        return None
    tz = _zone(prefs.quiet_tz)
    local = now.astimezone(tz)
    current = local.hour * 60 + local.minute
    inside = start <= current < end if start < end else (current >= start or current < end)
    if not inside:
        return None
    end_local = datetime.combine(local.date(), time(end // 60, end % 60), tzinfo=tz)
    if end_local <= local:
        end_local += timedelta(days=1)
    return end_local.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class Decision:
    #: SEND, HOLD (until ``release_at``), DOWNGRADE (send as push instead) or SKIP.
    outcome: str
    channel: NotificationChannel
    release_at: datetime | None = None
    reason: str = ""


def decide(
    prefs: PrefsView,
    severity: AlertSeverity,
    channel: NotificationChannel,
    now: datetime,
    *,
    use_prefs: bool = True,
    use_quiet: bool = True,
) -> Decision:
    """What to do with one alert on one channel for one user. Pure, so it is tested directly."""
    if use_prefs and channel not in channels_for(prefs, severity):
        return Decision("SKIP", channel, reason="channel turned off for this severity")
    if use_quiet:
        end = quiet_window_end(prefs, now)
        bypass = severity is AlertSeverity.CRITICAL and prefs.critical_bypass
        if end is not None and not bypass:
            if prefs.quiet_mode == "PUSH":
                if channel is NotificationChannel.PUSH:
                    return Decision("SEND", channel, reason="quiet hours: push only")
                return Decision(
                    "DOWNGRADE", NotificationChannel.PUSH, reason="quiet hours: sent as push"
                )
            return Decision("HOLD", channel, release_at=end, reason="held for quiet hours")
    return Decision("SEND", channel)


def severity_for_preset(preset_id: str) -> AlertSeverity:
    """Detection events: safety and intrusion are critical, the rest warn."""
    preset = get_preset(preset_id)
    if preset is not None and preset.category in (PresetCategory.SAFETY, PresetCategory.INTRUSION):
        return AlertSeverity.CRITICAL
    return AlertSeverity.WARNING


# ---------------------------------------------------------------- channel senders


@dataclass(frozen=True, slots=True)
class Recipient:
    user_id: str
    org_id: str
    email: str
    phone: str | None


@dataclass(frozen=True, slots=True)
class AlertMessage:
    severity: AlertSeverity
    title: str
    body: str
    #: App path such as ``/cameras/src_x``. Push sends the path, other channels the full URL.
    path: str | None = None


class ChannelSender(Protocol):
    async def send(self, recipient: Recipient, message: AlertMessage) -> bool: ...


def full_url(path: str | None) -> str | None:
    if not path:
        return None
    return f"{get_settings().WEB_BASE_URL.rstrip('/')}{path}"


def safe_path(path: str | None) -> str | None:
    """Only same-site paths are ever stored or pushed, never an absolute URL."""
    if not path:
        return None
    parts = urlsplit(path)
    if parts.scheme or parts.netloc or not path.startswith("/") or path.startswith("//"):
        return None
    return path[:500]


class PushChannel:
    def __init__(self, runtime) -> None:  # noqa: ANN001
        self.runtime = runtime

    async def send(self, recipient: Recipient, message: AlertMessage) -> bool:
        if not await self.runtime.feature_enabled(recipient.org_id, "feature.push"):
            return False
        payload = {"title": message.title[:100], "body": message.body[:200]}
        if message.path:
            payload["url"] = message.path
        outcome = await self.runtime.push_send(recipient.org_id, recipient.user_id, payload)
        return bool(outcome.sent > 0)


class EmailChannel:
    def __init__(self, sender: EmailSender) -> None:
        self.sender = sender

    async def send(self, recipient: Recipient, message: AlertMessage) -> bool:
        link = full_url(message.path)
        text = message.body + (f"\n\n{link}" if link else "")
        return await send_safely(
            self.sender,
            OutboundEmail(to=recipient.email, subject=f"VisionPilot: {message.title}", text=text),
        )


class HandlerChannel:
    """SMS and voice through the existing action handlers, so consent, caps and the
    registration check apply exactly as they do for trigger actions."""

    def __init__(self, channel: NotificationChannel) -> None:
        if channel not in (NotificationChannel.SMS, NotificationChannel.VOICE):
            raise ValueError("HandlerChannel supports SMS and VOICE")
        self.channel = channel

    async def send(self, recipient: Recipient, message: AlertMessage) -> bool:
        if not recipient.phone:
            return False
        ctx = ActionContext(
            event_id=f"alert-{recipient.user_id}",
            org_id=recipient.org_id,
            trigger_id="",
            trigger_name=message.title,
            source_id="",
            source_name=message.title,
            preset_label="Camera alert",
            summary=message.body,
            confidence=1.0,
            captured_at=datetime.now(UTC),
            event_url=full_url(message.path) or "",
            show_confidence=False,
        )
        if self.channel is NotificationChannel.SMS:
            sms_handler = SmsActionHandler()
            result = await sms_handler.execute(
                ctx,
                SmsConfig(recipients=[recipient.phone]),
                recipient.phone,
                dry_run=is_dry_run(),
            )
        else:
            voice_handler = VoiceActionHandler()
            result = await voice_handler.execute(
                ctx,
                VoiceConfig(recipients=[recipient.phone]),
                recipient.phone,
                dry_run=is_dry_run(),
            )
        if not result.ok:
            log.info(
                "%s alert to user %s not sent: %s",
                self.channel.value,
                recipient.user_id,
                result.error,
            )
        return bool(result.ok)


def default_senders(runtime, email_sender: EmailSender) -> dict[NotificationChannel, ChannelSender]:  # noqa: ANN001
    return {
        NotificationChannel.PUSH: PushChannel(runtime),
        NotificationChannel.EMAIL: EmailChannel(email_sender),
        NotificationChannel.SMS: HandlerChannel(NotificationChannel.SMS),
        NotificationChannel.VOICE: HandlerChannel(NotificationChannel.VOICE),
    }


# ---------------------------------------------------------------- dispatcher


@dataclass(frozen=True, slots=True)
class ChannelResult:
    channel: NotificationChannel
    outcome: str  # SENT, FAILED, HELD, SKIPPED
    reason: str = ""


class Dispatcher:
    def __init__(
        self, senders: Mapping[NotificationChannel, ChannelSender], flags: FlagService
    ) -> None:
        self.senders = senders
        self.flags = flags

    async def flag_state(
        self, session: AsyncSession, org_id: str, user_id: str | None
    ) -> tuple[bool, bool]:
        """``(use_prefs, use_quiet)`` for this organisation."""
        plan = (
            await session.execute(sa.select(Organization.plan).where(Organization.id == org_id))
        ).scalar_one_or_none()
        ctx = EvalContext(user_id=user_id, org_id=org_id, plan=plan)
        return (
            await self.flags.is_enabled(session, FLAG_CHANNEL_PREFS, ctx),
            await self.flags.is_enabled(session, FLAG_QUIET_HOURS, ctx),
        )

    async def load_prefs(self, session: AsyncSession, user_id: str) -> PrefsView:
        row = (
            await session.execute(
                sa.select(NotificationPrefs).where(NotificationPrefs.user_id == user_id)
            )
        ).scalar_one_or_none()
        return prefs_from_row(row)

    async def _send(
        self, channel: NotificationChannel, recipient: Recipient, message: AlertMessage
    ) -> bool:
        sender = self.senders.get(channel)
        if sender is None:
            return False
        try:
            return await sender.send(recipient, message)
        except Exception as exc:  # noqa: BLE001 - provider code is not ours
            log.warning("%s alert failed: %s", channel.value, type(exc).__name__)
            return False

    async def notify_user(
        self,
        session: AsyncSession,
        user: User,
        message: AlertMessage,
        now: datetime | None = None,
    ) -> list[ChannelResult]:
        """Send ``message`` to one user over their chosen channels, honouring quiet hours."""
        when = now or datetime.now(UTC)
        use_prefs, use_quiet = await self.flag_state(session, user.org_id, user.id)
        prefs = (
            await self.load_prefs(session, user.id) if (use_prefs or use_quiet) else DEFAULT_PREFS
        )
        base = channels_for(prefs if use_prefs else DEFAULT_PREFS, message.severity)
        recipient = Recipient(user.id, user.org_id, user.email, user.phone_e164)

        results: list[ChannelResult] = []
        to_send: list[NotificationChannel] = []
        for channel in base:
            decision = decide(
                prefs, message.severity, channel, when, use_prefs=False, use_quiet=use_quiet
            )
            if decision.outcome == "HOLD" and decision.release_at is not None:
                session.add(
                    HeldNotification(
                        org_id=user.org_id,
                        user_id=user.id,
                        severity=message.severity,
                        channel=channel,
                        title=message.title[:200],
                        body=message.body[:500],
                        url=message.path,
                        release_at=decision.release_at,
                    )
                )
                results.append(ChannelResult(channel, "HELD", decision.reason))
            elif decision.channel not in to_send:
                to_send.append(decision.channel)
        if any(r.outcome == "HELD" for r in results):
            await session.flush()

        for channel in to_send:
            ok = await self._send(channel, recipient, message)
            results.append(ChannelResult(channel, "SENT" if ok else "FAILED"))
        return results

    async def admins_of(self, session: AsyncSession, org_id: str) -> list[User]:
        rows = (
            await session.execute(
                sa.select(User)
                .where(
                    User.org_id == org_id,
                    User.is_active.is_(True),
                    User.is_suspended.is_(False),
                    User.role.in_([UserRole.OWNER, UserRole.ADMIN]),
                )
                .order_by(User.created_at.asc(), User.id.asc())
                .limit(MAX_ADMIN_FANOUT)
            )
        ).scalars()
        return list(rows)

    async def notify_admins(
        self, session: AsyncSession, org_id: str, message: AlertMessage, now: datetime | None = None
    ) -> int:
        """Last resort and default route for system alerts: every owner and admin."""
        count = 0
        for admin in await self.admins_of(session, org_id):
            results = await self.notify_user(session, admin, message, now)
            count += sum(1 for r in results if r.outcome in ("SENT", "HELD"))
        return count

    async def release_held(
        self, session: AsyncSession, now: datetime | None = None, batch: int = RELEASE_BATCH
    ) -> int:
        """Send alerts whose quiet window has ended. Each row is claimed with a conditional
        UPDATE, so two replicas running the sweep cannot both send it."""
        when = now or datetime.now(UTC)
        due = (
            (
                await session.execute(
                    sa.select(HeldNotification)
                    .where(
                        HeldNotification.status == HeldStatus.HELD,
                        HeldNotification.release_at <= when,
                    )
                    .order_by(HeldNotification.release_at.asc())
                    .limit(batch)
                )
            )
            .scalars()
            .all()
        )
        sent = 0
        for held in due:
            claim = await session.execute(
                sa.update(HeldNotification)
                .where(HeldNotification.id == held.id, HeldNotification.status == HeldStatus.HELD)
                .values(status=HeldStatus.SENT)
            )
            if rowcount(claim) == 0:
                continue
            user = (
                await session.execute(sa.select(User).where(User.id == held.user_id))
            ).scalar_one_or_none()
            if user is None or not user.is_active or user.is_suspended:
                held.status = HeldStatus.DROPPED
                continue
            recipient = Recipient(user.id, user.org_id, user.email, user.phone_e164)
            message = AlertMessage(held.severity, held.title, held.body, held.url)
            if await self._send(held.channel, recipient, message):
                sent += 1
            else:
                held.status = HeldStatus.DROPPED
        await session.flush()
        return sent


# ---------------------------------------------------------------- orchestrator gate


@dataclass(frozen=True, slots=True)
class GateVerdict:
    #: ALLOW, HOLD, DOWNGRADE or SKIP.
    kind: str
    reason: str = ""
    release_at: datetime | None = None
    recipient: Recipient | None = None


ALLOW = GateVerdict("ALLOW")


class DeliveryGate:
    """Applies a user's preferences to a trigger delivery whose target is that user."""

    def __init__(self, dispatcher: Dispatcher) -> None:
        self.dispatcher = dispatcher

    @staticmethod
    async def _resolve(
        session: AsyncSession, org_id: str, action_type: ActionType, target: str
    ) -> User | None:
        query = sa.select(User).where(User.org_id == org_id, User.is_active.is_(True))
        if action_type is ActionType.EMAIL:
            query = query.where(sa.func.lower(User.email) == target.strip().lower())
        elif action_type in (ActionType.SMS, ActionType.VOICE):
            query = query.where(User.phone_e164 == target)
        elif action_type is ActionType.PUSH and target != "*":
            query = query.where(User.id == target)
        else:
            return None
        return (await session.execute(query.limit(1))).scalar_one_or_none()

    async def check(
        self,
        session: AsyncSession,
        *,
        org_id: str,
        action_type: ActionType,
        target: str,
        severity: AlertSeverity,
        now: datetime | None = None,
    ) -> GateVerdict:
        channel = _ACTION_CHANNEL.get(action_type)
        if channel is None:
            return ALLOW
        use_prefs, use_quiet = await self.dispatcher.flag_state(session, org_id, None)
        if not (use_prefs or use_quiet):
            return ALLOW
        user = await self._resolve(session, org_id, action_type, target)
        if user is None:
            return ALLOW  # an address that is not a team member has no preferences
        prefs = await self.dispatcher.load_prefs(session, user.id)
        decision = decide(
            prefs,
            severity,
            channel,
            now or datetime.now(UTC),
            use_prefs=use_prefs,
            use_quiet=use_quiet,
        )
        if decision.outcome == "SEND":
            return ALLOW
        recipient = Recipient(user.id, user.org_id, user.email, user.phone_e164)
        return GateVerdict(decision.outcome, decision.reason, decision.release_at, recipient)

    async def downgrade(self, verdict: GateVerdict, message: AlertMessage) -> bool:
        if verdict.recipient is None:
            return False
        return await self.dispatcher._send(NotificationChannel.PUSH, verdict.recipient, message)  # noqa: SLF001
