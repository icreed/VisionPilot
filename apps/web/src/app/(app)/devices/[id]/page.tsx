'use client';

import { use, useCallback, useEffect, useState } from 'react';
import Link from 'next/link';
import { api } from '@/lib/api';
import { useAuth } from '@/lib/auth-context';
import { formatDateTime, formatRelative } from '@/lib/format';
import {
  Alert,
  Badge,
  Button,
  Card,
  CardHeader,
  Field,
  Input,
  Modal,
  Spinner,
  StatusBadge,
} from '@/components/ui';
import { InstallerWarnings, RelayStateBadge, TrustBadge } from '@/components/device-parts';
import type {
  Device,
  DeviceCommand,
  DeviceCredentials,
  DeviceProvision,
  DeviceStateEntry,
  DeviceTestResult,
  Page,
} from '@/lib/types';

export default function DeviceDetailPage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = use(params);
  const { canManage } = useAuth();
  const [device, setDevice] = useState<Device | null>(null);
  const [states, setStates] = useState<Page<DeviceStateEntry>>({ items: [], nextCursor: null });
  const [commands, setCommands] = useState<Page<DeviceCommand>>({ items: [], nextCursor: null });
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  // Test command
  const [duration, setDuration] = useState(10);
  const [pending, setPending] = useState<boolean | null>(null);
  const [sending, setSending] = useState(false);
  const [result, setResult] = useState<DeviceTestResult | null>(null);

  // One-time secrets, kept only in memory
  const [secret, setSecret] = useState<{ title: string; body: string } | null>(null);
  const [confirmRevoke, setConfirmRevoke] = useState(false);

  const reload = useCallback(async () => {
    try {
      const [d, s, c] = await Promise.all([
        api.get<Device>(`/devices/${id}`),
        api.get<Page<DeviceStateEntry>>(`/devices/${id}/states?limit=20`),
        api.get<Page<DeviceCommand>>(`/devices/${id}/commands?limit=20`),
      ]);
      setDevice(d);
      setStates(s);
      setCommands(c);
      setError(null);
    } catch (exception) {
      setError(exception instanceof Error ? exception.message : 'Could not load the device.');
    } finally {
      setLoading(false);
    }
  }, [id]);

  useEffect(() => {
    void reload();
  }, [reload]);

  const loadMore = async <T,>(
    path: string,
    page: Page<T>,
    set: (value: Page<T>) => void,
  ) => {
    if (!page.nextCursor) return;
    const next = await api.get<Page<T>>(
      `${path}?limit=20&cursor=${encodeURIComponent(page.nextCursor)}`,
    );
    set({ items: [...page.items, ...next.items], nextCursor: next.nextCursor });
  };

  const send = async () => {
    if (pending === null) return;
    setSending(true);
    try {
      setResult(
        await api.post<DeviceTestResult>(`/devices/${id}/test`, {
          state: pending,
          durationSeconds: pending ? duration : undefined,
        }),
      );
      setPending(null);
      await reload();
    } catch (exception) {
      setError(exception instanceof Error ? exception.message : 'Command failed.');
      setPending(null);
    } finally {
      setSending(false);
    }
  };

  const issueToken = async () => {
    try {
      const p = await api.post<DeviceProvision>(`/devices/${id}/provision`);
      setSecret({
        title: 'Claim token (shown once)',
        body: `${p.token}\n\nExpires ${formatDateTime(p.expiresAt)}`,
      });
      await reload();
    } catch (exception) {
      setError(exception instanceof Error ? exception.message : 'Could not issue a token.');
    }
  };

  const rotate = async () => {
    try {
      const c = await api.post<DeviceCredentials>(`/devices/${id}/rotate-credentials`);
      setSecret({
        title: 'New credentials (shown once)',
        body: JSON.stringify(c, null, 2),
      });
      await reload();
    } catch (exception) {
      setError(exception instanceof Error ? exception.message : 'Could not rotate credentials.');
    }
  };

  const revoke = async () => {
    setConfirmRevoke(false);
    try {
      await api.post(`/devices/${id}/revoke`);
      await reload();
    } catch (exception) {
      setError(exception instanceof Error ? exception.message : 'Could not revoke the device.');
    }
  };

  if (loading) {
    return (
      <div className="grid place-items-center py-24">
        <Spinner className="size-8 text-slate-400" />
      </div>
    );
  }
  if (!device) return <Alert tone="danger">{error ?? 'Device not found.'}</Alert>;

  const revoked = device.status === 'REVOKED';
  const canSend = canManage && !revoked && device.failSafeConfigured;

  return (
    <div className="space-y-6">
      <div>
        <Link href="/devices" className="text-sm text-slate-500 hover:text-slate-800">
          Back to devices
        </Link>
        <div className="mt-1 flex flex-wrap items-center gap-3">
          <h1 className="text-xl font-semibold text-slate-900">{device.name}</h1>
          <StatusBadge status={device.status} />
          <TrustBadge device={device} />
          <RelayStateBadge device={device} />
        </div>
        <p className="mt-1 text-xs text-slate-500">
          {device.kind.toLowerCase().replace(/_/g, ' ')}
          {device.firmwareVersion && ` · firmware ${device.firmwareVersion}`}
          {device.lastSeenAt && ` · seen ${formatRelative(device.lastSeenAt)}`}
        </p>
      </div>

      {error && <Alert tone="danger">{error}</Alert>}
      <InstallerWarnings device={device} />

      <Card>
        <CardHeader title="Safety" />
        <dl className="grid gap-3 px-5 py-4 text-sm sm:grid-cols-3">
          <div>
            <dt className="text-slate-500">Fail-safe state</dt>
            <dd className="text-slate-900">
              {device.failSafeConfigured ? (device.failSafeState ? 'On' : 'Off') : 'Not set'}
            </dd>
          </div>
          <div>
            <dt className="text-slate-500">Maximum on-time</dt>
            <dd className="text-slate-900">{device.maxOnSeconds} s</dd>
          </div>
          <div>
            <dt className="text-slate-500">Confirmation</dt>
            <dd className="text-slate-900">
              {device.requiresConfirmation ? 'Required for actions' : 'Not required'}
            </dd>
          </div>
        </dl>
        {!device.failSafeConfigured && (
          <div className="px-5 pb-4">
            <Alert tone="warning">
              No fail-safe state is set, so actions and test commands are blocked.
            </Alert>
          </div>
        )}
      </Card>

      {canManage && !revoked && (
        <Card>
          <CardHeader title="Test command" description="Sends a real signed command. Audited." />
          <div className="flex flex-wrap items-end gap-3 px-5 py-4">
            <div className="w-32">
              <Field label="On for (s)">
                <Input
                  type="number"
                  min={1}
                  max={3600}
                  value={duration}
                  onChange={(e) => setDuration(Math.max(1, Number(e.target.value) || 1))}
                />
              </Field>
            </div>
            <Button disabled={!canSend} onClick={() => setPending(true)}>
              Switch on
            </Button>
            <Button variant="secondary" disabled={!canSend} onClick={() => setPending(false)}>
              Switch off
            </Button>
          </div>
          {result && (
            <div className="px-5 pb-4">
              <Alert tone={result.ok ? 'success' : 'danger'}>
                {result.ok
                  ? 'The device confirmed the new state.'
                  : `Failed: ${result.error ?? 'no confirmation from the device'}`}
              </Alert>
            </div>
          )}
        </Card>
      )}

      {canManage && (
        <Card>
          <CardHeader title="Credentials" />
          <div className="flex flex-wrap gap-2 px-5 py-4">
            {device.kind === 'RELAY' && !revoked && (
              <Button variant="secondary" onClick={issueToken}>
                New claim token
              </Button>
            )}
            {device.kind === 'RELAY' && device.hasCredentials && !revoked && (
              <Button variant="secondary" onClick={rotate}>
                Rotate credentials
              </Button>
            )}
            {!revoked && (
              <Button variant="danger" onClick={() => setConfirmRevoke(true)}>
                Revoke device
              </Button>
            )}
            {revoked && <Badge tone="danger">revoked</Badge>}
          </div>
        </Card>
      )}

      <div className="grid gap-6 lg:grid-cols-2">
        <Card>
          <CardHeader title="State history" />
          <ul className="divide-y divide-slate-100">
            {states.items.length === 0 && (
              <li className="px-5 py-4 text-sm text-slate-500">No state reported yet.</li>
            )}
            {states.items.map((s) => (
              <li key={s.id} className="flex items-center justify-between px-5 py-2.5 text-sm">
                <span className="text-slate-800">
                  {s.online ? (s.reportedState ? 'On' : 'Off') : 'Offline'}
                </span>
                <span className="text-xs text-slate-500">{formatDateTime(s.at)}</span>
              </li>
            ))}
          </ul>
          {states.nextCursor && (
            <div className="border-t border-slate-100 p-3 text-center">
              <Button
                variant="ghost"
                onClick={() => loadMore(`/devices/${id}/states`, states, setStates)}
              >
                Load more
              </Button>
            </div>
          )}
        </Card>

        <Card>
          <CardHeader title="Commands" />
          <ul className="divide-y divide-slate-100">
            {commands.items.length === 0 && (
              <li className="px-5 py-4 text-sm text-slate-500">No commands yet.</li>
            )}
            {commands.items.map((c) => (
              <li key={c.id} className="px-5 py-2.5 text-sm">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-slate-800">
                    {c.desiredState ? `On${c.durationS ? ` for ${c.durationS}s` : ''}` : 'Off'}
                  </span>
                  <StatusBadge status={c.status} />
                </div>
                <p className="text-xs text-slate-500">
                  {formatDateTime(c.createdAt)}
                  {c.error && ` · ${c.error}`}
                </p>
              </li>
            ))}
          </ul>
          {commands.nextCursor && (
            <div className="border-t border-slate-100 p-3 text-center">
              <Button
                variant="ghost"
                onClick={() => loadMore(`/devices/${id}/commands`, commands, setCommands)}
              >
                Load more
              </Button>
            </div>
          )}
        </Card>
      </div>

      <Modal
        open={pending !== null}
        onClose={() => setPending(null)}
        title={pending ? 'Switch on?' : 'Switch off?'}
        footer={
          <>
            <Button variant="secondary" onClick={() => setPending(null)}>
              Cancel
            </Button>
            <Button loading={sending} onClick={send}>
              Confirm
            </Button>
          </>
        }
      >
        <p className="text-sm text-slate-700">
          {pending
            ? `This switches ${device.name} on for up to ${Math.min(duration, device.maxOnSeconds)} seconds.`
            : `This switches ${device.name} off.`}{' '}
          Check that nothing unsafe is connected to it.
        </p>
      </Modal>

      <Modal
        open={confirmRevoke}
        onClose={() => setConfirmRevoke(false)}
        title="Revoke this device?"
        footer={
          <>
            <Button variant="secondary" onClick={() => setConfirmRevoke(false)}>
              Cancel
            </Button>
            <Button variant="danger" onClick={revoke}>
              Revoke
            </Button>
          </>
        }
      >
        <p className="text-sm text-slate-700">
          Credentials are wiped and open commands fail. A revoked device is registered again,
          never revived.
        </p>
      </Modal>

      <Modal
        open={secret !== null}
        onClose={() => setSecret(null)}
        title={secret?.title ?? ''}
        footer={<Button onClick={() => setSecret(null)}>I copied it</Button>}
      >
        <Alert tone="warning">This is shown once and cannot be retrieved again.</Alert>
        <pre className="mt-3 overflow-x-auto rounded-md bg-slate-100 p-3 text-xs break-all whitespace-pre-wrap select-all">
          {secret?.body}
        </pre>
      </Modal>
    </div>
  );
}
