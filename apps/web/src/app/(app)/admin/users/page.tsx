'use client';

import { useCallback, useEffect, useState } from 'react';
import { api } from '@/lib/api';
import { useAuth } from '@/lib/auth-context';
import {
  Alert,
  Badge,
  Button,
  Card,
  CardHeader,
  EmptyState,
  Field,
  Input,
  Modal,
  Select,
  Spinner,
} from '@/components/ui';
import type { ActivityEntry, AdminUser, FeatureUsage, Page } from '@/lib/types';

const FEATURES = ['auth', 'flag', 'user', 'trigger', 'source', 'model_binding', 'action', 'plan', 'quota', 'billing'];

function message(exception: unknown, fallback: string): string {
  return exception instanceof Error ? exception.message : fallback;
}

/** Platform-admin view of users and what they do, feature by feature. Metadata only. */
export default function AdminUsersPage() {
  const { isPlatformAdmin } = useAuth();
  const [users, setUsers] = useState<AdminUser[]>([]);
  const [userCursor, setUserCursor] = useState<string | null>(null);
  const [query, setQuery] = useState('');
  const [activity, setActivity] = useState<ActivityEntry[]>([]);
  const [activityCursor, setActivityCursor] = useState<string | null>(null);
  const [feature, setFeature] = useState('');
  const [actorId, setActorId] = useState('');
  const [usage, setUsage] = useState<FeatureUsage[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [target, setTarget] = useState<{ user: AdminUser; suspend: boolean } | null>(null);
  const [reason, setReason] = useState('');

  const loadUsers = useCallback(
    async (cursor?: string) => {
      const params = new URLSearchParams({ limit: '50' });
      if (query.trim()) params.set('q', query.trim());
      if (cursor) params.set('cursor', cursor);
      try {
        const page = await api.get<Page<AdminUser>>(`/admin/users?${params}`);
        setUsers((current) => (cursor ? [...current, ...page.items] : page.items));
        setUserCursor(page.nextCursor);
        setError(null);
      } catch (exception) {
        setError(message(exception, 'Could not load users.'));
      } finally {
        setLoading(false);
      }
    },
    [query],
  );

  const loadActivity = useCallback(
    async (cursor?: string) => {
      const params = new URLSearchParams({ limit: '50' });
      if (feature) params.set('feature', feature);
      if (actorId.trim()) params.set('userId', actorId.trim());
      if (cursor) params.set('cursor', cursor);
      try {
        const page = await api.get<Page<ActivityEntry>>(`/admin/activity?${params}`);
        setActivity((current) => (cursor ? [...current, ...page.items] : page.items));
        setActivityCursor(page.nextCursor);
      } catch (exception) {
        setError(message(exception, 'Could not load activity.'));
      }
    },
    [feature, actorId],
  );

  useEffect(() => {
    if (!isPlatformAdmin) return;
    const timer = window.setTimeout(() => void loadUsers(), 250);
    return () => window.clearTimeout(timer);
  }, [loadUsers, isPlatformAdmin]);

  useEffect(() => {
    if (!isPlatformAdmin) return;
    const timer = window.setTimeout(() => void loadActivity(), 250);
    return () => window.clearTimeout(timer);
  }, [loadActivity, isPlatformAdmin]);

  useEffect(() => {
    if (!isPlatformAdmin) return;
    api
      .get<{ features: FeatureUsage[] }>('/admin/usage?days=7')
      .then((data) => setUsage(data.features))
      .catch(() => setUsage([]));
  }, [isPlatformAdmin]);

  const apply = async () => {
    if (!target) return;
    try {
      await api.post(
        `/admin/users/${target.user.id}/${target.suspend ? 'suspend' : 'reactivate'}`,
        { reason: reason.trim() },
      );
      setTarget(null);
      setReason('');
      await loadUsers();
      await loadActivity();
    } catch (exception) {
      setError(message(exception, 'Could not update the user.'));
    }
  };

  if (!isPlatformAdmin) {
    return <Alert tone="danger">Platform administrator access required.</Alert>;
  }

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-xl font-semibold text-slate-900">Users and activity</h1>
        <p className="mt-1 text-sm text-slate-500">
          Search users, suspend or reactivate accounts, and review activity by feature.
        </p>
      </div>

      {error && <Alert tone="danger">{error}</Alert>}

      {usage.length > 0 && (
        <div className="flex flex-wrap gap-2">
          {usage.map((entry) => (
            <Badge key={entry.feature} tone="info">
              {entry.feature}: {entry.count} (7d)
            </Badge>
          ))}
        </div>
      )}

      <Card>
        <CardHeader title="Users" />
        <div className="space-y-3 px-5 py-4">
          <Input
            placeholder="Search by email or name"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            aria-label="Search users"
          />
          {loading ? (
            <Spinner className="size-6 text-slate-400" />
          ) : users.length === 0 ? (
            <EmptyState title="No users" description="No user matches this search." />
          ) : (
            <ul className="divide-y divide-slate-100">
              {users.map((user) => (
                <li key={user.id} className="flex items-center justify-between gap-3 py-2.5">
                  <div className="min-w-0">
                    <p className="truncate text-sm text-slate-900">{user.email}</p>
                    <p className="text-xs text-slate-500">
                      {user.role.toLowerCase()} · {user.id}
                    </p>
                  </div>
                  <div className="flex items-center gap-2">
                    {user.isSuspended && <Badge tone="danger">suspended</Badge>}
                    {user.platformRole === 'NONE' && (
                      <Button
                        variant="secondary"
                        onClick={() => setTarget({ user, suspend: !user.isSuspended })}
                      >
                        {user.isSuspended ? 'Reactivate' : 'Suspend'}
                      </Button>
                    )}
                  </div>
                </li>
              ))}
            </ul>
          )}
          {userCursor && (
            <Button variant="secondary" onClick={() => void loadUsers(userCursor)}>
              Load more
            </Button>
          )}
        </div>
      </Card>

      <Card>
        <CardHeader title="Activity" description="Audit log, newest first." />
        <div className="space-y-3 px-5 py-4">
          <div className="grid grid-cols-2 gap-3">
            <Field label="Feature">
              <Select value={feature} onChange={(e) => setFeature(e.target.value)}>
                <option value="">All</option>
                {FEATURES.map((name) => (
                  <option key={name} value={name}>
                    {name}
                  </option>
                ))}
              </Select>
            </Field>
            <Field label="User id">
              <Input value={actorId} onChange={(e) => setActorId(e.target.value)} />
            </Field>
          </div>
          {activity.length === 0 ? (
            <EmptyState title="No activity" description="Nothing matches these filters." />
          ) : (
            <ul className="divide-y divide-slate-100 text-sm">
              {activity.map((entry) => (
                <li key={entry.id} className="py-2">
                  <span className="font-mono text-xs text-slate-900">{entry.action}</span>{' '}
                  <span className="text-xs text-slate-500">
                    {new Date(entry.createdAt).toLocaleString()} · {entry.targetType}{' '}
                    {entry.targetId ?? ''}
                  </span>
                </li>
              ))}
            </ul>
          )}
          {activityCursor && (
            <Button variant="secondary" onClick={() => void loadActivity(activityCursor)}>
              Load more
            </Button>
          )}
        </div>
      </Card>

      <Modal
        open={target !== null}
        onClose={() => setTarget(null)}
        title={target?.suspend ? 'Suspend user' : 'Reactivate user'}
        footer={
          <>
            <Button variant="secondary" onClick={() => setTarget(null)}>
              Cancel
            </Button>
            <Button onClick={() => void apply()} disabled={!reason.trim()}>
              Confirm
            </Button>
          </>
        }
      >
        <Field
          label="Reason"
          required
          hint={
            target?.suspend
              ? 'The user is signed out now and cannot sign in. Data is kept.'
              : 'Stored in the audit log.'
          }
        >
          <Input value={reason} maxLength={500} onChange={(e) => setReason(e.target.value)} />
        </Field>
      </Modal>
    </div>
  );
}
