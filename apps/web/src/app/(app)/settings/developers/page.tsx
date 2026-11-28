'use client';

import { useCallback, useEffect, useState } from 'react';
import { api } from '@/lib/api';
import { useAuth } from '@/lib/auth-context';
import { FlagGate } from '@/components/flag-gate';
import { Alert, Badge, Button, Card, CardHeader, Field, Input } from '@/components/ui';
import type { Page, PublicApiKey, WebhookDeliveryRow, WebhookEndpoint } from '@/lib/types';

function message(exception: unknown, fallback: string): string {
  return exception instanceof Error ? exception.message : fallback;
}

const SCOPES = ['events:read', 'cameras:read'];

export default function DevelopersPage() {
  const { canManage } = useAuth();
  if (!canManage) return <Alert tone="danger">Administrator access required.</Alert>;
  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-xl font-semibold text-slate-900">Developers</h1>
        <p className="mt-1 text-sm text-slate-500">
          API keys for the public API (documentation at /api/public/docs) and signed webhooks.
        </p>
      </div>
      <FlagGate flag="feature.public_api">
        <KeysCard />
      </FlagGate>
      <FlagGate flag="feature.outbound_webhooks">
        <WebhooksCard />
      </FlagGate>
    </div>
  );
}

function KeysCard() {
  const [keys, setKeys] = useState<PublicApiKey[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [name, setName] = useState('');
  const [scopes, setScopes] = useState<string[]>(['events:read']);
  const [secret, setSecret] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async (next?: string) => {
    try {
      const params = new URLSearchParams({ limit: '50' });
      if (next) params.set('cursor', next);
      const page = await api.get<Page<PublicApiKey>>(`/api-keys?${params}`);
      setKeys((current) => (next ? [...current, ...page.items] : page.items));
      setCursor(page.nextCursor);
    } catch (exception) {
      setError(message(exception, 'Could not load API keys.'));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const create = async () => {
    setError(null);
    try {
      const created = await api.post<PublicApiKey & { key: string }>('/api-keys', { name, scopes });
      setSecret(created.key);
      setName('');
      await load();
    } catch (exception) {
      setError(message(exception, 'Could not create the key.'));
    }
  };

  const revoke = async (id: string) => {
    try {
      await api.delete(`/api-keys/${id}`);
      await load();
    } catch (exception) {
      setError(message(exception, 'Could not revoke the key.'));
    }
  };

  return (
    <Card>
      <CardHeader title="API keys" />
      <div className="space-y-3 p-4">
        {error && <Alert tone="danger">{error}</Alert>}
        {secret && (
          <Alert tone="success">
            Copy this key now. It is shown once and cannot be retrieved later.
            <code className="mt-1 block break-all rounded bg-white/60 p-2 text-xs">{secret}</code>
          </Alert>
        )}
        <div className="flex flex-wrap items-end gap-3">
          <Field label="Name">
            <Input value={name} onChange={(e) => setName(e.target.value)} maxLength={120} />
          </Field>
          {SCOPES.map((scope) => (
            <label key={scope} className="flex items-center gap-1.5 text-sm text-slate-700">
              <input
                type="checkbox"
                checked={scopes.includes(scope)}
                onChange={(e) =>
                  setScopes((current) =>
                    e.target.checked ? [...current, scope] : current.filter((s) => s !== scope),
                  )
                }
              />
              {scope}
            </label>
          ))}
          <Button onClick={create} disabled={!name.trim() || scopes.length === 0}>
            Create key
          </Button>
        </div>
        <table className="w-full text-sm">
          <thead className="text-left text-slate-500">
            <tr>
              <th className="py-1">Name</th>
              <th>Key</th>
              <th>Scopes</th>
              <th>Last used</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {keys.map((key) => (
              <tr key={key.id} className="border-t border-slate-100">
                <td className="py-2">{key.name}</td>
                <td className="font-mono text-xs">vpk_{key.keyPrefix}_…</td>
                <td>{key.scopes.join(', ')}</td>
                <td>{key.lastUsedAt ? new Date(key.lastUsedAt).toLocaleString() : 'Never'}</td>
                <td>
                  {key.revokedAt ? (
                    <Badge tone="danger">Revoked</Badge>
                  ) : (
                    <Button variant="secondary" onClick={() => revoke(key.id)}>
                      Revoke
                    </Button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        {cursor && (
          <Button variant="secondary" onClick={() => load(cursor)}>
            Load more
          </Button>
        )}
      </div>
    </Card>
  );
}

function WebhooksCard() {
  const [endpoints, setEndpoints] = useState<WebhookEndpoint[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [url, setUrl] = useState('');
  const [secret, setSecret] = useState<string | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async (next?: string) => {
    try {
      const params = new URLSearchParams({ limit: '50' });
      if (next) params.set('cursor', next);
      const page = await api.get<Page<WebhookEndpoint>>(`/webhook-endpoints?${params}`);
      setEndpoints((current) => (next ? [...current, ...page.items] : page.items));
      setCursor(page.nextCursor);
    } catch (exception) {
      setError(message(exception, 'Could not load webhooks.'));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const act = async (run: () => Promise<void>, fallback: string) => {
    setError(null);
    try {
      await run();
      await load();
    } catch (exception) {
      setError(message(exception, fallback));
    }
  };

  return (
    <Card>
      <CardHeader title="Webhooks" />
      <div className="space-y-3 p-4">
        {error && <Alert tone="danger">{error}</Alert>}
        {secret && (
          <Alert tone="success">
            Signing secret (shown once). Verify <code>X-VisionPilot-Signature</code> as HMAC-SHA256
            of <code>timestamp.body</code>.
            <code className="mt-1 block break-all rounded bg-white/60 p-2 text-xs">{secret}</code>
          </Alert>
        )}
        <div className="flex flex-wrap items-end gap-3">
          <Field label="HTTPS endpoint URL">
            <Input
              value={url}
              onChange={(e) => setUrl(e.target.value)}
              placeholder="https://example.com/hooks/visionpilot"
            />
          </Field>
          <Button
            disabled={!url.startsWith('https://')}
            onClick={() =>
              act(async () => {
                const created = await api.post<WebhookEndpoint & { secret: string }>(
                  '/webhook-endpoints',
                  { url, eventTypes: ['*'] },
                );
                setSecret(created.secret);
                setUrl('');
              }, 'Could not add the endpoint.')
            }
          >
            Add endpoint
          </Button>
        </div>
        <ul className="divide-y divide-slate-100">
          {endpoints.map((endpoint) => (
            <li key={endpoint.id} className="space-y-2 py-3 text-sm">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="min-w-0">
                  <div className="truncate font-medium text-slate-900">{endpoint.url}</div>
                  <div className="space-x-1 text-xs text-slate-500">
                    {endpoint.active ? (
                      <Badge tone="success">Active</Badge>
                    ) : (
                      <Badge tone="danger">{endpoint.disabledReason ?? 'Disabled'}</Badge>
                    )}
                    {endpoint.rotatingUntil && <Badge tone="info">Rotating</Badge>}
                  </div>
                </div>
                <div className="flex flex-wrap gap-2">
                  <Button
                    variant="secondary"
                    onClick={() =>
                      act(async () => {
                        await api.post(`/webhook-endpoints/${endpoint.id}/test`);
                      }, 'Could not queue the test.')
                    }
                  >
                    Send test
                  </Button>
                  <Button
                    variant="secondary"
                    onClick={() =>
                      act(async () => {
                        const rotated = await api.post<{ secret: string }>(
                          `/webhook-endpoints/${endpoint.id}/rotate-secret`,
                        );
                        setSecret(rotated.secret);
                      }, 'Could not rotate the secret.')
                    }
                  >
                    Rotate secret
                  </Button>
                  <Button
                    variant="secondary"
                    onClick={() =>
                      act(async () => {
                        await api.patch(`/webhook-endpoints/${endpoint.id}`, {
                          active: !endpoint.active,
                        });
                      }, 'Could not update the endpoint.')
                    }
                  >
                    {endpoint.active ? 'Disable' : 'Enable'}
                  </Button>
                  <Button
                    variant="secondary"
                    onClick={() => setSelected(selected === endpoint.id ? null : endpoint.id)}
                  >
                    Delivery log
                  </Button>
                  <Button
                    variant="secondary"
                    onClick={() =>
                      act(async () => {
                        await api.delete(`/webhook-endpoints/${endpoint.id}`);
                      }, 'Could not delete the endpoint.')
                    }
                  >
                    Delete
                  </Button>
                </div>
              </div>
              {selected === endpoint.id && <DeliveryLog endpointId={endpoint.id} />}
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

function DeliveryLog({ endpointId }: { endpointId: string }) {
  const [rows, setRows] = useState<WebhookDeliveryRow[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(
    async (next?: string) => {
      try {
        const params = new URLSearchParams({ limit: '25' });
        if (next) params.set('cursor', next);
        const page = await api.get<Page<WebhookDeliveryRow>>(
          `/webhook-endpoints/${endpointId}/deliveries?${params}`,
        );
        setRows((current) => (next ? [...current, ...page.items] : page.items));
        setCursor(page.nextCursor);
      } catch (exception) {
        setError(message(exception, 'Could not load the delivery log.'));
      }
    },
    [endpointId],
  );

  useEffect(() => {
    void load();
  }, [load]);

  return (
    <div className="rounded-md bg-slate-50 p-3">
      {error && <Alert tone="danger">{error}</Alert>}
      {rows.length === 0 && !error && <p className="text-xs text-slate-500">No deliveries yet.</p>}
      <ul className="space-y-1 text-xs">
        {rows.map((row) => (
          <li key={row.id} className="flex flex-wrap gap-3">
            <span>{new Date(row.createdAt).toLocaleString()}</span>
            <span>{row.eventType}</span>
            <Badge
              tone={row.status === 'delivered' ? 'success' : row.status === 'failed' ? 'danger' : 'warning'}
            >
              {row.status}
            </Badge>
            <span>
              {row.attempts} attempt(s){row.lastStatusCode ? `, HTTP ${row.lastStatusCode}` : ''}
            </span>
            {row.lastError && <span className="text-red-700">{row.lastError}</span>}
          </li>
        ))}
      </ul>
      {cursor && (
        <Button variant="secondary" onClick={() => load(cursor)}>
          Load more
        </Button>
      )}
    </div>
  );
}
