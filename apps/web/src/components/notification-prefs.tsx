'use client';

import { useCallback, useEffect, useState } from 'react';
import { api } from '@/lib/api';
import { formatDateTime } from '@/lib/format';
import {
  Alert,
  Button,
  Card,
  CardHeader,
  Field,
  Input,
  Select,
  Spinner,
  Toggle,
} from '@/components/ui';
import type {
  AlertSeverity,
  NotificationChannel,
  NotificationPrefs,
  Page,
} from '@/lib/types';

const SEVERITIES: { id: AlertSeverity; label: string; hint: string }[] = [
  { id: 'INFO', label: 'Information', hint: 'A camera is back online.' },
  { id: 'WARNING', label: 'Warning', hint: 'A camera went offline, or a detection of low urgency.' },
  { id: 'CRITICAL', label: 'Critical', hint: 'Tamper alerts, safety and intrusion detections.' },
];

const CHANNELS: { id: NotificationChannel; label: string }[] = [
  { id: 'PUSH', label: 'Push' },
  { id: 'EMAIL', label: 'Email' },
  { id: 'SMS', label: 'SMS' },
  { id: 'VOICE', label: 'Voice call' },
];

interface Held {
  id: string;
  channel: NotificationChannel;
  title: string;
  releaseAt: string;
}

function message(exception: unknown, fallback: string): string {
  return exception instanceof Error ? exception.message : fallback;
}

export function PreferencesCard() {
  const [prefs, setPrefs] = useState<NotificationPrefs | null>(null);
  const [held, setHeld] = useState<Held[]>([]);
  const [heldCursor, setHeldCursor] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [saved, setSaved] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const loadHeld = useCallback(async (after: string | null) => {
    const query = new URLSearchParams({ limit: '10' });
    if (after) query.set('cursor', after);
    const page = await api.get<Page<Held>>(`/notifications/held?${query.toString()}`);
    setHeld((current) => (after ? [...current, ...page.items] : page.items));
    setHeldCursor(page.nextCursor);
  }, []);

  useEffect(() => {
    void (async () => {
      try {
        const loaded = await api.get<NotificationPrefs>('/notifications/prefs');
        setPrefs(loaded);
        if (loaded.quietHoursEnabled) await loadHeld(null);
      } catch (exception) {
        setError(message(exception, 'Could not load your preferences.'));
      }
    })();
  }, [loadHeld]);

  if (!prefs) {
    return (
      <Card>
        <div className="grid place-items-center py-10">
          {error ? <Alert tone="danger">{error}</Alert> : <Spinner className="size-6 text-slate-400" />}
        </div>
      </Card>
    );
  }

  const toggleChannel = (severity: AlertSeverity, channel: NotificationChannel) => {
    const current = prefs.channels[severity];
    const next = current.includes(channel)
      ? current.filter((c) => c !== channel)
      : [...current, channel];
    setPrefs({ ...prefs, channels: { ...prefs.channels, [severity]: next } });
    setSaved(false);
  };

  const update = (patch: Partial<NotificationPrefs>) => {
    setPrefs({ ...prefs, ...patch });
    setSaved(false);
  };

  const save = async () => {
    setBusy(true);
    setError(null);
    try {
      const body: Record<string, unknown> = {};
      if (prefs.channelPrefsEnabled) body.channels = prefs.channels;
      if (prefs.quietHoursEnabled) {
        body.quietEnabled = prefs.quietEnabled;
        body.quietStart = prefs.quietStart;
        body.quietEnd = prefs.quietEnd;
        body.quietTz = prefs.quietTz;
        body.criticalBypass = prefs.criticalBypass;
        body.quietMode = prefs.quietMode;
      }
      setPrefs(await api.put<NotificationPrefs>('/notifications/prefs', body));
      setSaved(true);
    } catch (exception) {
      setError(message(exception, 'Could not save your preferences.'));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Card>
      <CardHeader
        title="How alerts reach you"
        description="Choose where each kind of alert goes, and when to stay quiet."
        action={
          <Button loading={busy} onClick={save}>
            Save
          </Button>
        }
      />
      <div className="space-y-6 px-5 py-4">
        {error && <Alert tone="danger">{error}</Alert>}
        {saved && <Alert tone="success">Saved.</Alert>}

        {prefs.channelPrefsEnabled && (
          <div className="space-y-3">
            <h3 className="text-sm font-medium text-slate-900">Channels</h3>
            <div className="overflow-x-auto">
              <table className="w-full text-sm">
                <thead>
                  <tr className="text-left text-xs text-slate-500">
                    <th className="py-1 pr-4 font-medium">Alert</th>
                    {CHANNELS.map((c) => (
                      <th key={c.id} className="px-2 py-1 font-medium">
                        {c.label}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100">
                  {SEVERITIES.map((s) => (
                    <tr key={s.id}>
                      <td className="py-2 pr-4">
                        <p className="text-slate-800">{s.label}</p>
                        <p className="text-xs text-slate-500">{s.hint}</p>
                      </td>
                      {CHANNELS.map((c) => (
                        <td key={c.id} className="px-2 py-2">
                          <input
                            type="checkbox"
                            aria-label={`${s.label} by ${c.label}`}
                            checked={prefs.channels[s.id].includes(c.id)}
                            onChange={() => toggleChannel(s.id, c.id)}
                          />
                        </td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <p className="text-xs text-slate-500">
              SMS needs a phone number on your account. Voice calls also need a recorded
              consent for your number (below, admins only).
            </p>
          </div>
        )}

        {prefs.quietHoursEnabled && (
          <div className="space-y-3">
            <div className="flex items-center justify-between gap-3">
              <div>
                <h3 className="text-sm font-medium text-slate-900">Quiet hours</h3>
                <p className="text-xs text-slate-500">
                  Non-critical alerts wait until quiet hours end, or arrive as push only.
                </p>
              </div>
              <Toggle
                label="Quiet hours"
                checked={prefs.quietEnabled}
                onChange={(value) => update({ quietEnabled: value })}
              />
            </div>
            {prefs.quietEnabled && (
              <div className="grid gap-3 sm:grid-cols-4">
                <Field label="From">
                  <Input
                    type="time"
                    value={prefs.quietStart}
                    onChange={(event) => update({ quietStart: event.target.value })}
                  />
                </Field>
                <Field label="Until">
                  <Input
                    type="time"
                    value={prefs.quietEnd}
                    onChange={(event) => update({ quietEnd: event.target.value })}
                  />
                </Field>
                <Field label="Time zone" hint="For example Africa/Lagos">
                  <Input
                    value={prefs.quietTz}
                    onChange={(event) => update({ quietTz: event.target.value })}
                  />
                </Field>
                <Field label="During quiet hours">
                  <Select
                    value={prefs.quietMode}
                    onChange={(event) =>
                      update({ quietMode: event.target.value as 'HOLD' | 'PUSH' })
                    }
                  >
                    <option value="HOLD">Hold until they end</option>
                    <option value="PUSH">Send as push only</option>
                  </Select>
                </Field>
              </div>
            )}
            {prefs.quietEnabled && (
              <label className="flex items-center gap-2.5 text-sm text-slate-700">
                <input
                  type="checkbox"
                  checked={prefs.criticalBypass}
                  onChange={(event) => update({ criticalBypass: event.target.checked })}
                />
                Let critical alerts through during quiet hours
              </label>
            )}
            {held.length > 0 && (
              <div className="space-y-1">
                <h4 className="text-xs font-medium uppercase tracking-wide text-slate-500">
                  Waiting for quiet hours to end
                </h4>
                <ul className="divide-y divide-slate-100 text-sm">
                  {held.map((item) => (
                    <li key={item.id} className="flex justify-between gap-3 py-1.5">
                      <span className="truncate">
                        {item.title} <span className="text-xs text-slate-500">({item.channel})</span>
                      </span>
                      <span className="shrink-0 text-xs text-slate-500">
                        {formatDateTime(item.releaseAt)}
                      </span>
                    </li>
                  ))}
                </ul>
                {heldCursor && (
                  <Button variant="ghost" onClick={() => void loadHeld(heldCursor)}>
                    Load more
                  </Button>
                )}
              </div>
            )}
          </div>
        )}
      </div>
    </Card>
  );
}
