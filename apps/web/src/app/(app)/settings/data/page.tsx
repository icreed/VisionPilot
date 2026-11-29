'use client';

import { useCallback, useEffect, useState } from 'react';
import { api } from '@/lib/api';
import { useAuth } from '@/lib/auth-context';
import { FlagGate } from '@/components/flag-gate';
import { Alert, Badge, Button, Card, CardHeader, Field, Input } from '@/components/ui';
import type {
  CameraRetention,
  ComplianceStatus,
  DataExportRow,
  DeletionStatus,
  Page,
  RetentionSettings,
} from '@/lib/types';

function message(exception: unknown, fallback: string): string {
  return exception instanceof Error ? exception.message : fallback;
}

export default function DataPage() {
  const { canManage } = useAuth();
  if (!canManage) return <Alert tone="danger">Administrator access required.</Alert>;
  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-xl font-semibold text-slate-900">Data and privacy</h1>
        <p className="mt-1 text-sm text-slate-500">
          Retention, export of your data, and deleting your organisation.
        </p>
      </div>
      <FlagGate flag="feature.consent_notices">
        <StatusCard />
      </FlagGate>
      <FlagGate flag="feature.retention_settings">
        <RetentionCard />
      </FlagGate>
      <FlagGate flag="feature.tenant_export">
        <ExportCard />
      </FlagGate>
      <FlagGate flag="feature.tenant_deletion">
        <DeletionCard />
      </FlagGate>
    </div>
  );
}

function StatusCard() {
  const [status, setStatus] = useState<ComplianceStatus | null>(null);
  const [done, setDone] = useState(false);
  useEffect(() => {
    api.get<ComplianceStatus>('/compliance/status').then(setStatus).catch(() => undefined);
  }, []);
  if (!status) return null;
  return (
    <Card>
      <CardHeader title="Recording and signage" />
      <div className="space-y-2 p-4 text-sm text-slate-700">
        <p>
          Audio capture: <strong>{status.audioEnabled ? 'on' : 'off'}</strong>. Face recognition:{' '}
          <strong>{status.faceRecognition ? 'on' : 'not used'}</strong>.
        </p>
        <ul className="list-disc pl-5">
          {status.notices.map((notice) => (
            <li key={notice}>{notice}</li>
          ))}
        </ul>
        <p className="text-xs text-slate-500">Suggested sign: {status.signageText}</p>
        {done ? (
          <Badge tone="success">Acknowledged</Badge>
        ) : (
          <Button
            variant="secondary"
            onClick={async () => {
              await api.post('/compliance/consent-acknowledgement');
              setDone(true);
            }}
          >
            I will post signage and obtain consent where required
          </Button>
        )}
      </div>
    </Card>
  );
}

function RetentionCard() {
  const [settings, setSettings] = useState<RetentionSettings | null>(null);
  const [media, setMedia] = useState('');
  const [events, setEvents] = useState('');
  const [cameras, setCameras] = useState<CameraRetention[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);

  const loadCameras = useCallback(async (next?: string) => {
    const params = new URLSearchParams({ limit: '50' });
    if (next) params.set('cursor', next);
    const page = await api.get<Page<CameraRetention>>(`/compliance/retention/cameras?${params}`);
    setCameras((current) => (next ? [...current, ...page.items] : page.items));
    setCursor(page.nextCursor);
  }, []);

  useEffect(() => {
    api
      .get<RetentionSettings>('/compliance/retention')
      .then((s) => {
        setSettings(s);
        setMedia(String(s.mediaDays));
        setEvents(String(s.eventDays));
      })
      .catch((e) => setError(message(e, 'Could not load retention.')));
    loadCameras().catch((e) => setError(message(e, 'Could not load cameras.')));
  }, [loadCameras]);

  if (!settings) return error ? <Alert tone="danger">{error}</Alert> : null;

  return (
    <Card>
      <CardHeader title="Retention" />
      <div className="space-y-3 p-4">
        {error && <Alert tone="danger">{error}</Alert>}
        {saved && <Alert tone="success">Saved. Older footage is removed on the next sweep.</Alert>}
        {settings.onHold && (
          <Alert tone="warning">
            A legal hold is active. Nothing is deleted automatically until it is released.
          </Alert>
        )}
        <div className="flex flex-wrap items-end gap-3">
          <Field label={`Footage (days, ${settings.minDays} to ${settings.mediaMaxDays})`}>
            <Input type="number" value={media} onChange={(e) => setMedia(e.target.value)} />
          </Field>
          <Field label={`Event history (days, ${settings.minDays} to ${settings.eventMaxDays})`}>
            <Input type="number" value={events} onChange={(e) => setEvents(e.target.value)} />
          </Field>
          <Button
            onClick={async () => {
              setError(null);
              setSaved(false);
              try {
                setSettings(
                  await api.put<RetentionSettings>('/compliance/retention', {
                    mediaDays: Number(media),
                    eventDays: Number(events),
                  }),
                );
                setSaved(true);
              } catch (exception) {
                setError(message(exception, 'Could not save.'));
              }
            }}
          >
            Save
          </Button>
        </div>
        <table className="w-full text-sm">
          <thead className="text-left text-slate-500">
            <tr>
              <th className="py-1">Camera</th>
              <th>Override (days)</th>
              <th>Effective</th>
            </tr>
          </thead>
          <tbody>
            {cameras.map((camera) => (
              <CameraRow
                key={camera.id}
                camera={camera}
                max={settings.mediaMaxDays}
                onError={setError}
                onSaved={() => loadCameras()}
              />
            ))}
          </tbody>
        </table>
        {cursor && (
          <Button variant="secondary" onClick={() => loadCameras(cursor)}>
            Load more
          </Button>
        )}
      </div>
    </Card>
  );
}

function CameraRow({
  camera,
  max,
  onError,
  onSaved,
}: {
  camera: CameraRetention;
  max: number;
  onError: (value: string | null) => void;
  onSaved: () => void;
}) {
  const [value, setValue] = useState(camera.retentionDays?.toString() ?? '');
  return (
    <tr className="border-t border-slate-100">
      <td className="py-2">{camera.name}</td>
      <td>
        <Input
          type="number"
          min={1}
          max={max}
          value={value}
          placeholder="Default"
          onChange={(e) => setValue(e.target.value)}
          onBlur={async () => {
            onError(null);
            try {
              await api.put(`/compliance/retention/cameras/${camera.id}`, {
                days: value === '' ? null : Number(value),
              });
              onSaved();
            } catch (exception) {
              onError(message(exception, 'Could not save.'));
            }
          }}
        />
      </td>
      <td>{camera.effectiveDays} days</td>
    </tr>
  );
}

function ExportCard() {
  const [rows, setRows] = useState<DataExportRow[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async (next?: string) => {
    try {
      const params = new URLSearchParams({ limit: '20' });
      if (next) params.set('cursor', next);
      const page = await api.get<Page<DataExportRow>>(`/compliance/exports?${params}`);
      setRows((current) => (next ? [...current, ...page.items] : page.items));
      setCursor(page.nextCursor);
    } catch (exception) {
      setError(message(exception, 'Could not load exports.'));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  return (
    <Card>
      <CardHeader title="Export your data" />
      <div className="space-y-3 p-4">
        {error && <Alert tone="danger">{error}</Alert>}
        <p className="text-sm text-slate-600">
          A ZIP with your events, configuration and media. It is built in the background, and the
          download link is valid for a few minutes each time you ask for it.
        </p>
        <div className="flex gap-2">
          <Button
            onClick={async () => {
              setError(null);
              try {
                await api.post('/compliance/exports');
                await load();
              } catch (exception) {
                setError(message(exception, 'Could not start the export.'));
              }
            }}
          >
            Request export
          </Button>
          <Button variant="secondary" onClick={() => load()}>
            Refresh
          </Button>
        </div>
        <ul className="divide-y divide-slate-100 text-sm">
          {rows.map((row) => (
            <li key={row.id} className="flex items-center justify-between py-2">
              <span>
                {new Date(row.createdAt).toLocaleString()} <Badge tone="info">{row.status}</Badge>
              </span>
              {row.status === 'ready' && (
                <Button
                  variant="secondary"
                  onClick={async () => {
                    try {
                      const link = await api.post<{ url: string }>(
                        `/compliance/exports/${row.id}/download-link`,
                      );
                      window.location.assign(link.url);
                    } catch (exception) {
                      setError(message(exception, 'Could not create a download link.'));
                    }
                  }}
                >
                  Download
                </Button>
              )}
            </li>
          ))}
        </ul>
        {cursor && (
          <Button variant="secondary" onClick={() => load(cursor)}>
            Load more
          </Button>
        )}
      </div>
    </Card>
  );
}

function DeletionCard() {
  const { user } = useAuth();
  const [status, setStatus] = useState<DeletionStatus | null>(null);
  const [slug, setSlug] = useState('');
  const [password, setPassword] = useState('');
  const [code, setCode] = useState('');
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (user?.role !== 'OWNER') return;
    api.get<DeletionStatus>('/compliance/deletion').then(setStatus).catch(() => undefined);
  }, [user]);

  if (user?.role !== 'OWNER') {
    return (
      <Alert tone="info">Only the organisation owner can delete the organisation.</Alert>
    );
  }
  if (!status) return null;

  return (
    <Card>
      <CardHeader title="Delete this organisation" />
      <div className="space-y-3 p-4">
        {error && <Alert tone="danger">{error}</Alert>}
        {status.status === 'scheduled' ? (
          <>
            <Alert tone="warning">
              Deletion is scheduled for{' '}
              {status.scheduledFor ? new Date(status.scheduledFor).toLocaleString() : ''}.
              {status.onHold && ' A legal hold is active, so it will not run until released.'}
            </Alert>
            <Button
              variant="secondary"
              onClick={async () => {
                try {
                  setStatus(await api.delete<DeletionStatus>('/compliance/deletion'));
                } catch (exception) {
                  setError(message(exception, 'Could not cancel.'));
                }
              }}
            >
              Cancel deletion
            </Button>
          </>
        ) : (
          <>
            <p className="text-sm text-slate-600">
              After {status.graceDays} days all cameras, events, media and users are permanently
              deleted. You can cancel until then. Export your data first.
            </p>
            <div className="flex flex-wrap items-end gap-3">
              <Field label="Type the organisation slug">
                <Input value={slug} onChange={(e) => setSlug(e.target.value)} />
              </Field>
              <Field label="Your password">
                <Input
                  type="password"
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  autoComplete="current-password"
                />
              </Field>
              <Field label="Authenticator code (if two-factor is on)">
                <Input
                  value={code}
                  onChange={(e) => setCode(e.target.value)}
                  autoComplete="one-time-code"
                  inputMode="numeric"
                />
              </Field>
              <Button
                variant="danger"
                disabled={!slug || !password}
                onClick={async () => {
                  setError(null);
                  try {
                    setStatus(
                      await api.post<DeletionStatus>('/compliance/deletion', {
                        confirm: slug,
                        password,
                        ...(code ? { code } : {}),
                      }),
                    );
                    setPassword('');
                    setCode('');
                  } catch (exception) {
                    setError(message(exception, 'Could not schedule deletion.'));
                  }
                }}
              >
                Schedule deletion
              </Button>
            </div>
          </>
        )}
      </div>
    </Card>
  );
}
