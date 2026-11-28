'use client';

import { useCallback, useEffect, useState } from 'react';
import { api } from '@/lib/api';
import { useAuth } from '@/lib/auth-context';
import { FlagGate } from '@/components/flag-gate';
import { Alert, Badge, Button, Card, CardHeader, Field, Input } from '@/components/ui';
import type { DeletionAdminRow, LegalHold, Page } from '@/lib/types';

function message(exception: unknown, fallback: string): string {
  return exception instanceof Error ? exception.message : fallback;
}

/** Platform-admin view of legal holds and deletion receipts. */
export default function AdminCompliancePage() {
  const { isPlatformAdmin } = useAuth();
  if (!isPlatformAdmin) {
    return <Alert tone="danger">Platform administrator access required.</Alert>;
  }
  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-xl font-semibold text-slate-900">Compliance</h1>
        <p className="mt-1 text-sm text-slate-500">
          Legal holds stop retention deletion and tenant deletion for an organisation.
        </p>
      </div>
      <FlagGate flag="feature.tenant_deletion">
        <HoldsCard />
        <DeletionsCard />
      </FlagGate>
    </div>
  );
}

function HoldsCard() {
  const [holds, setHolds] = useState<LegalHold[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [orgId, setOrgId] = useState('');
  const [reason, setReason] = useState('');
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async (next?: string) => {
    try {
      const params = new URLSearchParams({ limit: '50', active: 'true' });
      if (next) params.set('cursor', next);
      const page = await api.get<Page<LegalHold>>(`/admin/compliance/legal-holds?${params}`);
      setHolds((current) => (next ? [...current, ...page.items] : page.items));
      setCursor(page.nextCursor);
    } catch (exception) {
      setError(message(exception, 'Could not load holds.'));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  return (
    <Card>
      <CardHeader title="Active legal holds" />
      <div className="space-y-3 p-4">
        {error && <Alert tone="danger">{error}</Alert>}
        <div className="flex flex-wrap items-end gap-3">
          <Field label="Organisation id">
            <Input value={orgId} onChange={(e) => setOrgId(e.target.value)} />
          </Field>
          <Field label="Reason">
            <Input value={reason} onChange={(e) => setReason(e.target.value)} maxLength={300} />
          </Field>
          <Button
            disabled={!orgId || reason.length < 3}
            onClick={async () => {
              setError(null);
              try {
                await api.post('/admin/compliance/legal-holds', { orgId, reason });
                setOrgId('');
                setReason('');
                await load();
              } catch (exception) {
                setError(message(exception, 'Could not place the hold.'));
              }
            }}
          >
            Place hold
          </Button>
        </div>
        <ul className="divide-y divide-slate-100 text-sm">
          {holds.map((hold) => (
            <li key={hold.id} className="flex items-center justify-between py-2">
              <span>
                <code>{hold.orgId}</code> {hold.reason}
              </span>
              <Button
                variant="secondary"
                onClick={async () => {
                  await api.delete(`/admin/compliance/legal-holds/${hold.id}`);
                  await load();
                }}
              >
                Release
              </Button>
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

function DeletionsCard() {
  const [rows, setRows] = useState<DeletionAdminRow[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async (next?: string) => {
    try {
      const params = new URLSearchParams({ limit: '50' });
      if (next) params.set('cursor', next);
      const page = await api.get<Page<DeletionAdminRow>>(`/admin/compliance/deletions?${params}`);
      setRows((current) => (next ? [...current, ...page.items] : page.items));
      setCursor(page.nextCursor);
    } catch (exception) {
      setError(message(exception, 'Could not load deletions.'));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  return (
    <Card>
      <CardHeader title="Deletion requests and receipts" />
      <div className="space-y-3 p-4">
        {error && <Alert tone="danger">{error}</Alert>}
        <ul className="divide-y divide-slate-100 text-sm">
          {rows.map((row) => (
            <li key={row.id} className="py-2">
              <code>{row.orgId}</code> <Badge tone="info">{row.status}</Badge> scheduled{' '}
              {new Date(row.scheduledFor).toLocaleDateString()}
              {row.completedAt && ` , completed ${new Date(row.completedAt).toLocaleString()}`}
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
