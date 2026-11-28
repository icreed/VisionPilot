'use client';

import { useCallback, useEffect, useState } from 'react';
import { api } from '@/lib/api';
import { useAuth } from '@/lib/auth-context';
import { FlagGate } from '@/components/flag-gate';
import { formatRelative } from '@/lib/format';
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
import type { Page, UserRole } from '@/lib/types';

interface Invite {
  id: string;
  email: string;
  role: UserRole;
  status: 'pending' | 'used' | 'expired';
  expiresAt: string;
  createdAt: string;
}

const PAGE_SIZE = 25;

function message(exception: unknown, fallback: string): string {
  return exception instanceof Error ? exception.message : fallback;
}

export default function TeamPage() {
  const { canManage } = useAuth();
  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-xl font-semibold text-slate-900">Team</h1>
        <p className="mt-1 text-sm text-slate-500">Invite people to your organisation.</p>
      </div>
      {canManage ? (
        <FlagGate flag="feature.invites">
          <Invites />
        </FlagGate>
      ) : (
        <Alert tone="info">Only owners and admins can manage invites.</Alert>
      )}
    </div>
  );
}

function Invites() {
  const { user } = useAuth();
  const [items, setItems] = useState<Invite[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [email, setEmail] = useState('');
  const [role, setRole] = useState<UserRole>('MEMBER');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async (after: string | null) => {
    const params = new URLSearchParams({ limit: String(PAGE_SIZE) });
    if (after) params.set('cursor', after);
    const page = await api.get<Page<Invite>>(`/invites?${params}`);
    setItems((current) => (after ? [...current, ...page.items] : page.items));
    setCursor(page.nextCursor);
  }, []);

  useEffect(() => {
    load(null)
      .catch((exception) => setError(message(exception, 'Could not load invites.')))
      .finally(() => setLoading(false));
  }, [load]);

  const invite = async (event: React.FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await api.post('/invites', { email, role });
      setEmail('');
      await load(null);
    } catch (exception) {
      setError(message(exception, 'Could not send the invite.'));
    } finally {
      setBusy(false);
    }
  };

  const revoke = async (id: string) => {
    setError(null);
    try {
      await api.delete(`/invites/${id}`);
      await load(null);
    } catch (exception) {
      setError(message(exception, 'Could not revoke the invite.'));
    }
  };

  return (
    <Card>
      <CardHeader title="Invites" />
      <div className="space-y-4 p-4">
        {error && <Alert tone="danger">{error}</Alert>}
        <form onSubmit={invite} className="grid gap-3 sm:grid-cols-[1fr_10rem_auto] sm:items-end">
          <Field label="Email">
            <Input
              type="email"
              required
              value={email}
              onChange={(event) => setEmail(event.target.value)}
            />
          </Field>
          <Field label="Role">
            <Select value={role} onChange={(event) => setRole(event.target.value as UserRole)}>
              <option value="MEMBER">Member</option>
              <option value="ADMIN">Admin</option>
              {user?.role === 'OWNER' && <option value="OWNER">Owner</option>}
            </Select>
          </Field>
          <Button type="submit" loading={busy}>
            Send invite
          </Button>
        </form>

        {loading ? (
          <Spinner className="size-6 text-slate-400" />
        ) : items.length === 0 ? (
          <EmptyState title="No invites yet" description="Invite a teammate by email above." />
        ) : (
          <ul className="divide-y divide-slate-100">
            {items.map((item) => (
              <li key={item.id} className="flex items-center justify-between gap-3 py-2 text-sm">
                <div className="min-w-0">
                  <p className="truncate text-slate-900">{item.email}</p>
                  <p className="text-xs text-slate-500">
                    {item.role.toLowerCase()}, sent {formatRelative(item.createdAt)}
                  </p>
                </div>
                <div className="flex items-center gap-2">
                  <Badge tone={item.status === 'pending' ? 'info' : 'neutral'}>{item.status}</Badge>
                  {item.status === 'pending' && (
                    <Button variant="ghost" onClick={() => revoke(item.id)}>
                      Revoke
                    </Button>
                  )}
                </div>
              </li>
            ))}
          </ul>
        )}
        {cursor && (
          <Button variant="secondary" onClick={() => load(cursor)}>
            Load more
          </Button>
        )}
      </div>
    </Card>
  );
}
