'use client';

import { useCallback, useEffect, useState } from 'react';
import { api } from '@/lib/api';
import { useAuth } from '@/lib/auth-context';
import { formatDateTime, formatRelative } from '@/lib/format';
import { FlagGate } from '@/components/flag-gate';
import {
  Alert,
  Badge,
  Button,
  Card,
  EmptyState,
  Field,
  Input,
  Modal,
  Spinner,
} from '@/components/ui';
import type { Connector, ConnectorCreated, Page } from '@/lib/types';

const PAGE_SIZE = 25;

export default function ConnectorsPage() {
  return (
    <FlagGate
      flag="feature.connector"
      loadingFallback={
        <div className="grid place-items-center py-24">
          <Spinner className="size-8 text-slate-400" />
        </div>
      }
      fallback={<Alert tone="warning">On-site connectors are not enabled for this account.</Alert>}
    >
      <ConnectorsList />
    </FlagGate>
  );
}

function ConnectorBadge({ connector }: { connector: Connector }) {
  if (connector.status === 'REVOKED') return <Badge tone="danger">revoked</Badge>;
  if (connector.status === 'PENDING') return <Badge tone="warning">waiting for claim</Badge>;
  return connector.online ? (
    <Badge tone="success">online</Badge>
  ) : (
    <Badge tone="danger">offline</Badge>
  );
}

function ConnectorsList() {
  const { canManage } = useAuth();
  const [items, setItems] = useState<Connector[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadingMore, setLoadingMore] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);
  const [name, setName] = useState('');
  const [busy, setBusy] = useState(false);
  const [created, setCreated] = useState<ConnectorCreated | null>(null);
  const [revoking, setRevoking] = useState<Connector | null>(null);

  const load = useCallback(async (after: string | null) => {
    const query = new URLSearchParams({ limit: String(PAGE_SIZE) });
    if (after) query.set('cursor', after);
    try {
      const page = await api.get<Page<Connector>>(`/connectors?${query.toString()}`);
      setItems((current) => (after ? [...current, ...page.items] : page.items));
      setCursor(page.nextCursor);
      setError(null);
    } catch (exception) {
      setError(exception instanceof Error ? exception.message : 'Could not load connectors.');
    }
  }, []);

  useEffect(() => {
    void load(null).finally(() => setLoading(false));
  }, [load]);

  const more = async () => {
    setLoadingMore(true);
    await load(cursor);
    setLoadingMore(false);
  };

  const register = async () => {
    setBusy(true);
    setError(null);
    try {
      const result = await api.post<ConnectorCreated>('/connectors', { name: name.trim() });
      setCreated(result);
      setName('');
      await load(null);
    } catch (exception) {
      setError(exception instanceof Error ? exception.message : 'Could not register.');
    } finally {
      setBusy(false);
    }
  };

  const revoke = async () => {
    if (!revoking) return;
    setBusy(true);
    try {
      await api.post<{ ok: boolean }>(`/connectors/${revoking.id}/revoke`);
      setRevoking(null);
      await load(null);
    } catch (exception) {
      setError(exception instanceof Error ? exception.message : 'Could not revoke.');
    } finally {
      setBusy(false);
    }
  };

  const closeAdd = () => {
    setAdding(false);
    setCreated(null);
  };

  if (loading) {
    return (
      <div className="grid place-items-center py-24">
        <Spinner className="size-8 text-slate-400" />
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold text-slate-900">Connectors</h1>
          <p className="mt-1 text-sm text-slate-500">
            Boxes on your site that pull local cameras and reach local devices. They only make
            outbound connections.
          </p>
        </div>
        {canManage && <Button onClick={() => setAdding(true)}>Add connector</Button>}
      </div>

      {error && <Alert tone="danger">{error}</Alert>}

      <Card>
        {items.length === 0 ? (
          <EmptyState
            title="No connectors yet"
            description="Register a connector, then claim it on the site box with the one-time token."
          />
        ) : (
          <ul className="divide-y divide-slate-100">
            {items.map((connector) => (
              <li
                key={connector.id}
                className="flex flex-wrap items-center justify-between gap-3 px-4 py-4 sm:px-5"
              >
                <div className="min-w-0">
                  <p className="truncate text-sm font-medium text-slate-900">{connector.name}</p>
                  <p className="mt-0.5 text-xs text-slate-500">
                    {connector.lastHeartbeatAt
                      ? `seen ${formatRelative(connector.lastHeartbeatAt)}`
                      : 'never seen'}
                    {connector.version ? ` · v${connector.version}` : ''}
                    {connector.status === 'ACTIVE'
                      ? ` · ${connector.queueDepth} state reports queued`
                      : ''}
                  </p>
                  {connector.capabilities.length > 0 && (
                    <p className="mt-0.5 text-xs text-slate-400">
                      {connector.capabilities.map((c) => c.replace(/_/g, ' ')).join(', ')}
                    </p>
                  )}
                </div>
                <div className="flex items-center gap-2">
                  <ConnectorBadge connector={connector} />
                  {canManage && connector.status !== 'REVOKED' && (
                    <Button variant="secondary" onClick={() => setRevoking(connector)}>
                      Revoke
                    </Button>
                  )}
                </div>
              </li>
            ))}
          </ul>
        )}
      </Card>

      {cursor && (
        <div className="flex justify-center">
          <Button variant="secondary" onClick={more} disabled={loadingMore}>
            {loadingMore ? 'Loading...' : 'Load more'}
          </Button>
        </div>
      )}

      <Modal
        open={adding}
        onClose={closeAdd}
        title={created ? 'Claim this connector' : 'Add connector'}
        footer={
          created ? (
            <Button onClick={closeAdd}>Done</Button>
          ) : (
            <>
              <Button variant="secondary" onClick={closeAdd}>
                Cancel
              </Button>
              <Button onClick={register} disabled={busy || name.trim().length === 0}>
                {busy ? 'Registering...' : 'Register'}
              </Button>
            </>
          )
        }
      >
        {created ? (
          <div className="space-y-3 text-sm text-slate-700">
            <Alert tone="warning">
              This token is shown once and expires {formatDateTime(created.expiresAt)}. Copy it now.
            </Alert>
            <code className="block break-all rounded bg-slate-100 p-3 text-xs">{created.token}</code>
            <p>
              On the site box run <code>visionpilot-connector claim &lt;token&gt;</code>, then{' '}
              <code>visionpilot-connector run</code>.
            </p>
          </div>
        ) : (
          <Field label="Name" hint="For example, the site or building it sits in.">
            <Input value={name} maxLength={120} onChange={(e) => setName(e.target.value)} />
          </Field>
        )}
      </Modal>

      <Modal
        open={revoking !== null}
        onClose={() => setRevoking(null)}
        title="Revoke connector"
        footer={
          <>
            <Button variant="secondary" onClick={() => setRevoking(null)}>
              Cancel
            </Button>
            <Button variant="danger" onClick={revoke} disabled={busy}>
              {busy ? 'Revoking...' : 'Revoke'}
            </Button>
          </>
        }
      >
        <p className="text-sm text-slate-700">
          {revoking?.name} will stop receiving cameras and commands immediately. This cannot be
          undone; register a new connector to replace it.
        </p>
      </Modal>
    </div>
  );
}
