"""Trigger active windows.

Schedules are the cheapest false-positive filter available: "person in the yard" is noise
at 2pm and an incident at 2am. Ingest applies this before any upload or GPU work, so a
trigger outside its window costs nothing at all. The API re-checks on the way out, because
the two can disagree if a schedule is edited mid-flight.
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .contracts import Schedule


def _to_minutes(value: str) -> int:
    hours, minutes = value.split(":")
    return int(hours) * 60 + int(minutes)


def is_within_schedule(
    schedule: Schedule | None,
    at: datetime,
    fallback_tz: str = "UTC",
) -> bool:
    """Is ``at`` inside the schedule? ``None`` means always active.

    Ranges that wrap midnight (22:00 -> 06:00) are the common case for security monitoring
    and are handled explicitly. For a wrapping range the day-of-week test applies to the day
    the window *opened*, which is what people mean by "weeknights" — a Friday 01:00 alert
    belongs to Thursday night.
    """
    if schedule is None:
        return True

    try:
        tz = ZoneInfo(schedule.tz or fallback_tz)
    except (ZoneInfoNotFoundError, ValueError):
        # An unknown zone must never silently disable monitoring.
        tz = ZoneInfo("UTC")

    local = at.astimezone(tz)
    minutes = local.hour * 60 + local.minute
    iso_day = local.isoweekday()  # 1 = Monday .. 7 = Sunday

    days = schedule.days or []
    ranges = schedule.ranges or []

    def day_allowed(day: int) -> bool:
        return not days or day in days

    if not ranges:
        return day_allowed(iso_day)

    for window in ranges:
        start = _to_minutes(window.start)
        end = _to_minutes(window.end)

        if start <= end:
            if start <= minutes < end and day_allowed(iso_day):
                return True
        else:
            # Wraps midnight.
            if minutes >= start and day_allowed(iso_day):
                return True
            previous_day = 7 if iso_day == 1 else iso_day - 1
            if minutes < end and day_allowed(previous_day):
                return True

    return False
