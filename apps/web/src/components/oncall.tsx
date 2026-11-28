'use client';

import { useCallback, useEffect, useState } from 'react';
import { api } from '@/lib/api';
import { useAuth } from '@/lib/auth-context';
import { formatDateTime } from '@/lib/format';
import {
  Alert,
  Badge,
  Button,
  Card,
  CardHeader,
  EmptyState,
  Field,
  Input,
  Select,
  Spinner,
} from '@/components/ui';
import type {
  OnCallCurrent,
  OnCallPage,
  OnCallSchedule,
  OnCallShift,
  Page,
} from '@/lib/types';

const PAGE_SIZE = 25;

function message(exception: unknown, fallback: string): string {
  return exception instanceof Error ? exception.message : fallback;
}

function toIso(local: string): string {
  return new Date(local).toISOString();
}

export function OnCallCard() {
  const { canManage } = useAuth();
  const [schedules, setSchedules] = useState<OnCallSchedule[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [name, setName] = useState('');
  const [timezone, setTimezone] = useState(
    Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC',
  );
  const [minutes, setMinutes] = useState('5');

  const load = useCallback(async (after: string | null) => {
    const query = new URLSearchParams({ limit: String(PAGE_SIZE) });
    if (after) query.set('cursor', after);
    const page = await api.get<Page<OnCallSchedule>>(`/oncall/schedules?${query.toString()}`);
    setSchedules((current) => (after ? [...current, ...page.items] : page.items));
    setCursor(page.nextCursor);
    setSelected((current) => current ?? page.items[0]?.id ?? null);
  }, []);

  useEffect(() => {
    load(null)
      .catch((exception) => setError(message(exception, 'Could not load schedules.')))
      .finally(() => setLoading(false));
  }, [load]);

  const create = async () => {
    setBusy(true);
    setError(null);
    try {
      const created = await api.post<OnCallSchedule>('/oncall/schedules', {
        name: name.trim(),
        timezone,
        escalateAfterSeconds: Math.round(Number(minutes) * 60),
      });
      setName('');
      await load(null);
      setSelected(created.id);
    } catch (exception) {
      setError(message(exception, 'Could not create the schedule.'));
    } finally {
      setBusy(false);
    }
  };

  const remove = async (id: string) => {
    setBusy(true);
    setError(null);
    try {
      await api.delete(`/oncall/schedules/${id}`);
      setSelected(null);
      await load(null);
    } catch (exception) {
      setError(message(exception, 'Could not delete the schedule.'));
    } finally {
      setBusy(false);
    }
  };

  const active = schedules.find((s) => s.id === selected) ?? null;

  return (
    <>
      <Card>
        <CardHeader
          title="On-call"
          description="Who gets paged first, and who is next when nobody acknowledges in time."
        />
        <div className="space-y-4 px-5 py-4">
          {error && <Alert tone="danger">{error}</Alert>}
          {loading ? (
            <Spinner className="size-6 text-slate-400" />
          ) : schedules.length === 0 ? (
            <EmptyState
              title="No schedules"
              description={
                canManage
                  ? 'Create a schedule, then add shifts for the people on call.'
                  : 'An admin has not set up on-call yet.'
              }
            />
          ) : (
            <div className="flex flex-wrap items-center gap-2">
              {schedules.map((s) => (
                <button
                  key={s.id}
                  type="button"
                  onClick={() => setSelected(s.id)}
                  className={`rounded-md border px-3 py-1.5 text-sm ${
                    s.id === selected
                      ? 'border-blue-600 bg-blue-50 text-blue-900'
                      : 'border-slate-300 text-slate-700 hover:bg-slate-50'
                  }`}
                >
                  {s.name} {!s.enabled && <Badge>off</Badge>}
                </button>
              ))}
              {cursor && (
                <Button variant="ghost" onClick={() => void load(cursor)}>
                  More
                </Button>
              )}
            </div>
          )}

          {canManage && (
            <div className="grid gap-3 sm:grid-cols-4">
              <Field label="New schedule">
                <Input value={name} onChange={(event) => setName(event.target.value)} />
              </Field>
              <Field label="Time zone">
                <Input value={timezone} onChange={(event) => setTimezone(event.target.value)} />
              </Field>
              <Field label="Escalate after (minutes)">
                <Input
                  type="number"
                  min={1}
                  value={minutes}
                  onChange={(event) => setMinutes(event.target.value)}
                />
              </Field>
              <div className="flex items-end">
                <Button loading={busy} disabled={!name.trim()} onClick={create}>
                  Create
                </Button>
              </div>
            </div>
          )}
        </div>
      </Card>

      {active && (
        <>
          <ScheduleDetail
            key={active.id}
            schedule={active}
            onDelete={canManage ? () => remove(active.id) : undefined}
          />
          <PagesCard key={`pages-${active.id}`} schedule={active} />
        </>
      )}
    </>
  );
}

function ScheduleDetail({
  schedule,
  onDelete,
}: {
  schedule: OnCallSchedule;
  onDelete?: () => void;
}) {
  const { canManage } = useAuth();
  const [shifts, setShifts] = useState<OnCallShift[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [current, setCurrent] = useState<OnCallCurrent | null>(null);
  const [people, setPeople] = useState<{ id: string; email: string }[]>([]);
  const [userId, setUserId] = useState('');
  const [tier, setTier] = useState('0');
  const [startsAt, setStartsAt] = useState('');
  const [endsAt, setEndsAt] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const loadShifts = useCallback(
    async (after: string | null) => {
      const query = new URLSearchParams({ limit: String(PAGE_SIZE) });
      if (after) query.set('cursor', after);
      const page = await api.get<Page<OnCallShift>>(
        `/oncall/schedules/${schedule.id}/shifts?${query.toString()}`,
      );
      setShifts((existing) => (after ? [...existing, ...page.items] : page.items));
      setCursor(page.nextCursor);
    },
    [schedule.id],
  );

  const refresh = useCallback(async () => {
    await loadShifts(null);
    setCurrent(await api.get<OnCallCurrent>(`/oncall/schedules/${schedule.id}/current`));
  }, [loadShifts, schedule.id]);

  useEffect(() => {
    refresh().catch((exception) => setError(message(exception, 'Could not load shifts.')));
  }, [refresh]);

  useEffect(() => {
    if (!canManage) return;
    // Admins only. Reads up to five pages of 100 people; a larger team can still type a user id.
    void (async () => {
      const found: { id: string; email: string }[] = [];
      let after: string | null = null;
      try {
        for (let i = 0; i < 5; i += 1) {
          const query = new URLSearchParams({ limit: '100' });
          if (after) query.set('cursor', after);
          const page: Page<{ id: string; email: string }> = await api.get(
            `/oncall/people?${query.toString()}`,
          );
          found.push(...page.items);
          after = page.nextCursor;
          if (!after) break;
        }
      } catch {
        // Fall back to typing an id.
      }
      setPeople(found);
    })();
  }, [canManage]);

  const add = async () => {
    setBusy(true);
    setError(null);
    try {
      await api.post(`/oncall/schedules/${schedule.id}/shifts`, {
        userId: userId.trim(),
        tier: Number(tier),
        startsAt: toIso(startsAt),
        endsAt: toIso(endsAt),
      });
      await refresh();
    } catch (exception) {
      setError(message(exception, 'Could not add the shift.'));
    } finally {
      setBusy(false);
    }
  };

  const removeShift = async (id: string) => {
    setBusy(true);
    try {
      await api.delete(`/oncall/shifts/${id}`);
      await refresh();
    } catch (exception) {
      setError(message(exception, 'Could not remove the shift.'));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Card>
      <CardHeader
        title={schedule.name}
        description={`Escalates after ${Math.round(schedule.escalateAfterSeconds / 60)} min without acknowledgement. Time zone ${schedule.timezone}.`}
        action={
          onDelete ? (
            <Button variant="danger" disabled={busy} onClick={onDelete}>
              Delete
            </Button>
          ) : undefined
        }
      />
      <div className="space-y-4 px-5 py-4">
        {error && <Alert tone="danger">{error}</Alert>}
        <p className="text-sm text-slate-700">
          On call now:{' '}
          {current && current.users.length > 0
            ? `${current.users.map((u) => u.name ?? u.email).join(', ')} (tier ${current.tier})`
            : 'nobody. Alerts go to the organisation admins.'}
        </p>

        {canManage && (
          <div className="grid gap-3 sm:grid-cols-5">
            <Field label="Person">
              {people.length > 0 ? (
                <Select value={userId} onChange={(event) => setUserId(event.target.value)}>
                  <option value="">Choose</option>
                  {people.map((p) => (
                    <option key={p.id} value={p.id}>
                      {p.email}
                    </option>
                  ))}
                </Select>
              ) : (
                <Input
                  placeholder="usr_..."
                  value={userId}
                  onChange={(event) => setUserId(event.target.value)}
                />
              )}
            </Field>
            <Field label="Tier" hint="0 is paged first">
              <Input
                type="number"
                min={0}
                max={5}
                value={tier}
                onChange={(event) => setTier(event.target.value)}
              />
            </Field>
            <Field label="From">
              <Input
                type="datetime-local"
                value={startsAt}
                onChange={(event) => setStartsAt(event.target.value)}
              />
            </Field>
            <Field label="Until">
              <Input
                type="datetime-local"
                value={endsAt}
                onChange={(event) => setEndsAt(event.target.value)}
              />
            </Field>
            <div className="flex items-end">
              <Button loading={busy} disabled={!userId || !startsAt || !endsAt} onClick={add}>
                Add shift
              </Button>
            </div>
          </div>
        )}

        {shifts.length === 0 ? (
          <EmptyState title="No shifts" description="Nobody is scheduled on call." />
        ) : (
          <ul className="divide-y divide-slate-100 text-sm">
            {shifts.map((shift) => (
              <li key={shift.id} className="flex items-center justify-between gap-3 py-2">
                <span className="min-w-0 truncate">
                  <Badge>tier {shift.tier}</Badge> {shift.userEmail ?? shift.userId}
                  <span className="ml-2 text-xs text-slate-500">
                    {formatDateTime(shift.startsAt)} to {formatDateTime(shift.endsAt)}
                  </span>
                </span>
                {canManage && (
                  <Button variant="ghost" disabled={busy} onClick={() => removeShift(shift.id)}>
                    Remove
                  </Button>
                )}
              </li>
            ))}
          </ul>
        )}
        {cursor && (
          <Button variant="secondary" onClick={() => void loadShifts(cursor)}>
            Load more
          </Button>
        )}
      </div>
    </Card>
  );
}

function PagesCard({ schedule }: { schedule: OnCallSchedule }) {
  const { canManage } = useAuth();
  const [pages, setPages] = useState<OnCallPage[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async (after: string | null) => {
    const query = new URLSearchParams({ limit: '10' });
    if (after) query.set('cursor', after);
    const page = await api.get<Page<OnCallPage>>(`/oncall/pages?${query.toString()}`);
    setPages((current) => (after ? [...current, ...page.items] : page.items));
    setCursor(page.nextCursor);
  }, []);

  useEffect(() => {
    load(null).catch((exception) => setError(message(exception, 'Could not load pages.')));
  }, [load]);

  const act = async (action: () => Promise<unknown>, fallback: string) => {
    setBusy(true);
    setError(null);
    try {
      await action();
      await load(null);
    } catch (exception) {
      setError(message(exception, fallback));
    } finally {
      setBusy(false);
    }
  };

  const tone = (status: OnCallPage['status']) =>
    status === 'ACKED' ? 'success' : status === 'EXHAUSTED' ? 'danger' : 'warning';

  return (
    <Card>
      <CardHeader
        title="Pages"
        description="Alerts sent to whoever is on call."
        action={
          canManage ? (
            <Button
              variant="secondary"
              loading={busy}
              onClick={() =>
                act(
                  () =>
                    api.post('/oncall/pages', {
                      scheduleId: schedule.id,
                      severity: 'INFO',
                      title: 'On-call test page',
                      body: 'This is a test. Acknowledge it to stop escalation.',
                    }),
                  'Could not send the test page.',
                )
              }
            >
              Send test page
            </Button>
          ) : undefined
        }
      />
      <div className="space-y-3 px-5 py-4">
        {error && <Alert tone="danger">{error}</Alert>}
        {pages.length === 0 ? (
          <EmptyState title="No pages yet" description="Camera alerts page the on-call person." />
        ) : (
          <ul className="divide-y divide-slate-100 text-sm">
            {pages.map((p) => (
              <li key={p.id} className="flex items-center justify-between gap-3 py-2">
                <div className="min-w-0">
                  <p className="truncate text-slate-800">
                    {p.title} <Badge tone={tone(p.status)}>{p.status.toLowerCase()}</Badge>
                  </p>
                  <p className="text-xs text-slate-500">
                    {formatDateTime(p.createdAt)}
                    {p.escalationCount > 0 && ` · escalated ${p.escalationCount}x`}
                  </p>
                </div>
                {p.status !== 'ACKED' && (
                  <Button
                    variant="secondary"
                    disabled={busy}
                    onClick={() =>
                      act(() => api.post(`/oncall/pages/${p.id}/ack`), 'Could not acknowledge.')
                    }
                  >
                    Acknowledge
                  </Button>
                )}
              </li>
            ))}
          </ul>
        )}
        {cursor && (
          <Button variant="secondary" onClick={() => void load(cursor)}>
            Load more
          </Button>
        )}
      </div>
    </Card>
  );
}
