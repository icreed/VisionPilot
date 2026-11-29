"""Per-user alert preferences (channels per severity, quiet hours) and held alerts.

Each part is behind its own flag: channel choices by ``feature.channel_prefs`` and quiet hours by
``feature.quiet_hours``. The route answers 404 while both are off, and a request that sets a field
belonging to an off feature is refused the same way. A user only ever reads and writes their own
row, so there is no org-wide read of other people's schedules.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import Field, field_validator
from visionpilot_core.enums import AlertSeverity, HeldStatus, NotificationChannel
from visionpilot_core.schema import CamelModel

from ..deps import ClientIpDep, CurrentUserDep, SessionDep, require_member
from ..models import HeldNotification, NotificationPrefs
from ..pagination import Page, paginate
from ..services import audit
from ..services.camera_sources import flag_on
from ..services.notifications import (
    DEFAULT_CHANNELS,
    FLAG_CHANNEL_PREFS,
    FLAG_QUIET_HOURS,
    prefs_from_row,
    valid_hhmm,
)

router = APIRouter(
    prefix="/notifications",
    tags=["notifications"],
    dependencies=[Depends(require_member)],
)


class PrefsOut(CamelModel):
    channels: dict[str, list[NotificationChannel]]
    defaults: dict[str, list[NotificationChannel]]
    quiet_enabled: bool
    quiet_start: str
    quiet_end: str
    quiet_tz: str
    critical_bypass: bool
    quiet_mode: Literal["HOLD", "PUSH"]
    channel_prefs_enabled: bool
    quiet_hours_enabled: bool


class PrefsUpdate(CamelModel):
    channels: dict[str, list[NotificationChannel]] | None = None
    quiet_enabled: bool | None = None
    quiet_start: str | None = Field(default=None, min_length=5, max_length=5)
    quiet_end: str | None = Field(default=None, min_length=5, max_length=5)
    quiet_tz: str | None = Field(default=None, min_length=1, max_length=64)
    critical_bypass: bool | None = None
    quiet_mode: Literal["HOLD", "PUSH"] | None = None

    @field_validator("channels")
    @classmethod
    def _severities(cls, value):  # noqa: ANN001, ANN206
        if value is None:
            return value
        allowed = {s.value for s in AlertSeverity}
        if set(value) - allowed:
            raise ValueError("unknown severity")
        return {k: list(dict.fromkeys(v)) for k, v in value.items()}

    @field_validator("quiet_start", "quiet_end")
    @classmethod
    def _clock(cls, value):  # noqa: ANN001, ANN206
        if value is not None and not valid_hhmm(value):
            raise ValueError("use HH:MM, 24 hour clock")
        return value

    @field_validator("quiet_tz")
    @classmethod
    def _zone(cls, value):  # noqa: ANN001, ANN206
        if value is None:
            return value
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("unknown time zone") from None
        return value


class HeldOut(CamelModel):
    id: str
    severity: AlertSeverity
    channel: NotificationChannel
    title: str
    body: str
    release_at: datetime
    status: HeldStatus
    created_at: datetime


def _not_found() -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")


async def _features(
    request: Request, session: SessionDep, user: CurrentUserDep
) -> tuple[bool, bool]:
    flags = request.app.state.flags
    prefs_on = await flag_on(flags, session, user.org_id, user.id, FLAG_CHANNEL_PREFS)
    quiet_on = await flag_on(flags, session, user.org_id, user.id, FLAG_QUIET_HOURS)
    if not (prefs_on or quiet_on):
        raise _not_found()
    return prefs_on, quiet_on


def _out(row: NotificationPrefs | None, prefs_on: bool, quiet_on: bool) -> PrefsOut:
    view = prefs_from_row(row)
    defaults = {s.value: list(c) for s, c in DEFAULT_CHANNELS.items()}
    chosen = {
        s: list(view.channels.get(s, defaults[s])) if view.channels else defaults[s]
        for s in defaults
    }
    return PrefsOut(
        channels=chosen,  # type: ignore[arg-type]
        defaults=defaults,  # type: ignore[arg-type]
        quiet_enabled=view.quiet_enabled,
        quiet_start=view.quiet_start,
        quiet_end=view.quiet_end,
        quiet_tz=view.quiet_tz,
        critical_bypass=view.critical_bypass,
        quiet_mode=view.quiet_mode,  # type: ignore[arg-type]
        channel_prefs_enabled=prefs_on,
        quiet_hours_enabled=quiet_on,
    )


@router.get("/prefs", response_model=PrefsOut)
async def get_prefs(request: Request, session: SessionDep, user: CurrentUserDep) -> PrefsOut:
    prefs_on, quiet_on = await _features(request, session, user)
    row = (
        await session.execute(
            sa.select(NotificationPrefs).where(NotificationPrefs.user_id == user.id)
        )
    ).scalar_one_or_none()
    return _out(row, prefs_on, quiet_on)


@router.put("/prefs", response_model=PrefsOut)
async def put_prefs(
    body: PrefsUpdate,
    request: Request,
    session: SessionDep,
    user: CurrentUserDep,
    ip: ClientIpDep,
) -> PrefsOut:
    prefs_on, quiet_on = await _features(request, session, user)
    quiet_fields = (
        body.quiet_enabled,
        body.quiet_start,
        body.quiet_end,
        body.quiet_tz,
        body.critical_bypass,
        body.quiet_mode,
    )
    if (body.channels is not None and not prefs_on) or (
        any(v is not None for v in quiet_fields) and not quiet_on
    ):
        raise _not_found()

    row = (
        await session.execute(
            sa.select(NotificationPrefs).where(NotificationPrefs.user_id == user.id)
        )
    ).scalar_one_or_none()
    if row is None:
        row = NotificationPrefs(
            user_id=user.id,
            org_id=user.org_id,
            quiet_enabled=False,
            quiet_start="22:00",
            quiet_end="07:00",
            quiet_tz="UTC",
            critical_bypass=True,
            quiet_mode="HOLD",
            channels={},
        )
        session.add(row)
    if body.channels is not None:
        row.channels = {k: [c.value for c in v] for k, v in body.channels.items()}
    for field in (
        "quiet_enabled",
        "quiet_start",
        "quiet_end",
        "quiet_tz",
        "critical_bypass",
        "quiet_mode",
    ):
        value = getattr(body, field)
        if value is not None:
            setattr(row, field, value)
    if row.quiet_enabled and row.quiet_start == row.quiet_end:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Quiet hours start and end must differ",
        )
    await audit.record(
        session,
        action="notifications.prefs_updated",
        target_type="notification_prefs",
        target_id=user.id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
    )
    await session.commit()
    return _out(row, prefs_on, quiet_on)


@router.get("/held", response_model=Page[HeldOut])
async def list_held(
    request: Request,
    session: SessionDep,
    user: CurrentUserDep,
    limit: Annotated[int | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[HeldOut]:
    """The caller's own alerts waiting for quiet hours to end."""
    await _features(request, session, user)
    query = sa.select(HeldNotification).where(
        HeldNotification.user_id == user.id,
        HeldNotification.org_id == user.org_id,
        HeldNotification.status == HeldStatus.HELD,
    )
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=HeldNotification.created_at,
        id_col=HeldNotification.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
    )
    return Page[HeldOut](
        items=[
            HeldOut(
                id=r[0].id,
                severity=r[0].severity,
                channel=r[0].channel,
                title=r[0].title,
                body=r[0].body,
                release_at=r[0].release_at,
                status=r[0].status,
                created_at=r[0].created_at,
            )
            for r in rows
        ],
        next_cursor=next_cursor,
    )
