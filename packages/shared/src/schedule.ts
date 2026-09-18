import { z } from 'zod';

/**
 * Trigger active windows.
 *
 * Schedules are the cheapest false-positive filter available: "person in the yard"
 * is noise at 2pm and an incident at 2am. Evaluated before any GPU work, so a
 * trigger outside its window costs nothing.
 */

const hhmm = z
  .string()
  .regex(/^([01]\d|2[0-3]):[0-5]\d$/, 'Expected HH:MM in 24-hour form');

export const timeRangeSchema = z.object({
  from: hhmm,
  to: hhmm,
});
export type TimeRange = z.infer<typeof timeRangeSchema>;

export const scheduleSchema = z.object({
  /** IANA zone, e.g. "Africa/Lagos". Falls back to the source's timezone. */
  tz: z.string().optional(),
  /** ISO weekdays, 1 = Monday .. 7 = Sunday. Omit or empty = every day. */
  days: z.array(z.number().int().min(1).max(7)).optional(),
  /** Empty or omitted = all day. */
  ranges: z.array(timeRangeSchema).optional(),
});
export type Schedule = z.infer<typeof scheduleSchema>;

/** Minutes since local midnight, and ISO weekday, for an instant in a zone. */
function localParts(at: Date, tz: string): { minutes: number; isoDay: number } {
  const fmt = new Intl.DateTimeFormat('en-GB', {
    timeZone: tz,
    hour: '2-digit',
    minute: '2-digit',
    weekday: 'short',
    hour12: false,
  });
  const parts = fmt.formatToParts(at);
  const get = (t: string) => parts.find((p) => p.type === t)?.value ?? '';

  const hour = Number.parseInt(get('hour'), 10);
  const minute = Number.parseInt(get('minute'), 10);
  const weekdayMap: Record<string, number> = {
    Mon: 1,
    Tue: 2,
    Wed: 3,
    Thu: 4,
    Fri: 5,
    Sat: 6,
    Sun: 7,
  };

  return {
    // Intl renders midnight as "24" in some environments; normalise to 0.
    minutes: (hour % 24) * 60 + minute,
    isoDay: weekdayMap[get('weekday')] ?? 1,
  };
}

/**
 * Is `at` inside the schedule?
 *
 * Ranges that wrap midnight (22:00 -> 06:00) are the common case for security
 * monitoring, so they are handled explicitly. For a wrapping range the day-of-week
 * check applies to the day the window *opened*, which is what users mean by
 * "weeknights": a Friday 01:00 alert belongs to Thursday night.
 */
export function isWithinSchedule(
  schedule: Schedule | null | undefined,
  at: Date,
  fallbackTz = 'UTC',
): boolean {
  if (!schedule) return true;

  const tz = schedule.tz ?? fallbackTz;
  const { minutes, isoDay } = localParts(at, tz);

  const ranges = schedule.ranges ?? [];
  const days = schedule.days ?? [];
  const dayAllowed = (d: number) => days.length === 0 || days.includes(d);

  if (ranges.length === 0) return dayAllowed(isoDay);

  const toMinutes = (v: string) => {
    const [h, m] = v.split(':');
    return Number.parseInt(h!, 10) * 60 + Number.parseInt(m!, 10);
  };

  for (const range of ranges) {
    const from = toMinutes(range.from);
    const to = toMinutes(range.to);

    if (from <= to) {
      if (minutes >= from && minutes < to && dayAllowed(isoDay)) return true;
    } else {
      // Wraps midnight.
      if (minutes >= from && dayAllowed(isoDay)) return true;
      // Early-morning tail belongs to the previous day's window.
      const previousDay = isoDay === 1 ? 7 : isoDay - 1;
      if (minutes < to && dayAllowed(previousDay)) return true;
    }
  }

  return false;
}
