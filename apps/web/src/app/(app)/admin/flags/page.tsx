'use client';

import { useCallback, useEffect, useMemo, useState } from 'react';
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
  Toggle,
} from '@/components/ui';
import type { AdminFlag, AdminFlagDetail, Page } from '@/lib/types';

const PAGE_SIZE = 100;

function message(exception: unknown, fallback: string): string {
  return exception instanceof Error ? exception.message : fallback;
}

/**
 * Platform-admin feature flags: turn a feature or UI component on or off without a deploy.
 *
 * Every change asks for a reason and is written to the audit log. Kill switches and flags
 * marked critical need an explicit confirmation.
 */
export default function FlagsPage() {
  const { isPlatformAdmin } = useAuth();
  const [flags, setFlags] = useState<AdminFlag[]>([]);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [query, setQuery] = useState('');
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState<{ flag: AdminFlag; enabled: boolean } | null>(null);
  const [detailKey, setDetailKey] = useState<string | null>(null);

  const load = useCallback(
    async (cursor?: string) => {
      const params = new URLSearchParams({ limit: String(PAGE_SIZE) });
      if (query.trim()) params.set('q', query.trim());
      if (cursor) params.set('cursor', cursor);
      try {
        const page = await api.get<Page<AdminFlag>>(`/admin/flags?${params}`);
        setFlags((current) => (cursor ? [...current, ...page.items] : page.items));
        setNextCursor(page.nextCursor);
        setError(null);
      } catch (exception) {
        setError(message(exception, 'Could not load flags.'));
      } finally {
        setLoading(false);
      }
    },
    [query],
  );

  useEffect(() => {
    if (!isPlatformAdmin) return;
    const timer = window.setTimeout(() => void load(), 250);
    return () => window.clearTimeout(timer);
  }, [load, isPlatformAdmin]);

  const groups = useMemo(() => {
    const out = new Map<string, AdminFlag[]>();
    for (const flag of flags) {
      const prefix = flag.key.split('.')[0] ?? 'other';
      out.set(prefix, [...(out.get(prefix) ?? []), flag]);
    }
    return [...out.entries()];
  }, [flags]);

  if (!isPlatformAdmin) {
    return <Alert tone="danger">Platform administrator access required.</Alert>;
  }

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-xl font-semibold text-slate-900">Feature flags</h1>
        <p className="mt-1 text-sm text-slate-500">
          Turn features and UI components on or off. Changes apply within about 30 seconds
          and are recorded in the audit log.
        </p>
      </div>

      {error && <Alert tone="danger">{error}</Alert>}

      <Input
        placeholder="Search flags by key"
        value={query}
        onChange={(event) => setQuery(event.target.value)}
        aria-label="Search flags"
      />

      {loading ? (
        <div className="grid place-items-center py-16">
          <Spinner className="size-8 text-slate-400" />
        </div>
      ) : groups.length === 0 ? (
        <Card>
          <EmptyState title="No flags found" description="Try a different search." />
        </Card>
      ) : (
        groups.map(([prefix, items]) => (
          <Card key={prefix}>
            <CardHeader title={prefix} description={`${items.length} flag(s)`} />
            <ul className="divide-y divide-slate-100">
              {items.map((flag) => (
                <li key={flag.key} className="flex items-center justify-between gap-4 px-5 py-3">
                  <button
                    type="button"
                    className="min-w-0 text-left"
                    onClick={() => setDetailKey(flag.key)}
                  >
                    <span className="font-mono text-sm text-slate-900">{flag.key}</span>
                    <span className="mt-0.5 block truncate text-xs text-slate-500">
                      {flag.description}
                    </span>
                  </button>
                  <div className="flex shrink-0 items-center gap-3">
                    {(flag.kind === 'kill_switch' || flag.critical) && (
                      <Badge tone="danger">critical</Badge>
                    )}
                    {flag.overrideCount > 0 && (
                      <Badge tone="info">{flag.overrideCount} override(s)</Badge>
                    )}
                    {flag.rolloutPercent < 100 && <Badge>{flag.rolloutPercent}%</Badge>}
                    <Toggle
                      checked={flag.enabled}
                      label={`Toggle ${flag.key}`}
                      onChange={(enabled) => setPending({ flag, enabled })}
                    />
                  </div>
                </li>
              ))}
            </ul>
          </Card>
        ))
      )}

      {nextCursor && (
        <Button variant="secondary" onClick={() => void load(nextCursor)}>
          Load more
        </Button>
      )}

      <ToggleDialog
        pending={pending}
        onClose={() => setPending(null)}
        onDone={() => {
          setPending(null);
          void load();
        }}
      />
      <DetailDialog flagKey={detailKey} onClose={() => setDetailKey(null)} onChanged={() => void load()} />
    </div>
  );
}

function ToggleDialog({
  pending,
  onClose,
  onDone,
}: {
  pending: { flag: AdminFlag; enabled: boolean } | null;
  onClose: () => void;
  onDone: () => void;
}) {
  const [reason, setReason] = useState('');
  const [confirmed, setConfirmed] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    setReason('');
    setConfirmed(false);
    setError(null);
  }, [pending]);

  if (!pending) return null;
  const critical = pending.flag.kind === 'kill_switch' || pending.flag.critical;

  const submit = async () => {
    setBusy(true);
    try {
      await api.patch(`/admin/flags/${pending.flag.key}`, {
        enabled: pending.enabled,
        reason: reason.trim(),
        confirm: confirmed,
      });
      onDone();
    } catch (exception) {
      setError(message(exception, 'Could not update the flag.'));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal
      open
      onClose={onClose}
      title={`${pending.enabled ? 'Enable' : 'Disable'} ${pending.flag.key}`}
      footer={
        <>
          <Button variant="secondary" onClick={onClose}>
            Cancel
          </Button>
          <Button
            onClick={() => void submit()}
            disabled={busy || !reason.trim() || (critical && !confirmed)}
          >
            Apply
          </Button>
        </>
      }
    >
      <div className="space-y-4">
        {error && <Alert tone="danger">{error}</Alert>}
        <Field label="Reason" required hint="Stored in the audit log.">
          <Input value={reason} maxLength={500} onChange={(e) => setReason(e.target.value)} />
        </Field>
        {critical && (
          <label className="flex items-start gap-2 text-sm text-slate-800">
            <input
              type="checkbox"
              checked={confirmed}
              onChange={(e) => setConfirmed(e.target.checked)}
              className="mt-0.5"
            />
            This is a critical flag. I understand the impact of changing it.
          </label>
        )}
      </div>
    </Modal>
  );
}

function DetailDialog({
  flagKey,
  onClose,
  onChanged,
}: {
  flagKey: string | null;
  onClose: () => void;
  onChanged: () => void;
}) {
  const [detail, setDetail] = useState<AdminFlagDetail | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [scope, setScope] = useState<'user' | 'org' | 'plan'>('org');
  const [scopeRef, setScopeRef] = useState('');
  const [enabled, setEnabled] = useState(false);
  const [reason, setReason] = useState('');

  const load = useCallback(async () => {
    if (!flagKey) return;
    try {
      setDetail(await api.get<AdminFlagDetail>(`/admin/flags/${flagKey}`));
      setError(null);
    } catch (exception) {
      setError(message(exception, 'Could not load the flag.'));
    }
  }, [flagKey]);

  useEffect(() => {
    setDetail(null);
    void load();
  }, [load]);

  if (!flagKey) return null;
  const critical = detail ? detail.kind === 'kill_switch' || detail.critical : false;

  const addRule = async () => {
    try {
      await api.post(`/admin/flags/${flagKey}/rules`, {
        scope,
        scopeRef: scopeRef.trim(),
        enabled,
        reason: reason.trim(),
        confirm: critical,
      });
      setScopeRef('');
      await load();
      onChanged();
    } catch (exception) {
      setError(message(exception, 'Could not save the override.'));
    }
  };

  const removeRule = async (ruleId: string) => {
    try {
      await api.delete(
        `/admin/flags/${flagKey}/rules/${ruleId}?reason=${encodeURIComponent(reason.trim() || 'removed')}`,
      );
      await load();
      onChanged();
    } catch (exception) {
      setError(message(exception, 'Could not remove the override.'));
    }
  };

  return (
    <Modal open onClose={onClose} title={flagKey}>
      {error && <Alert tone="danger">{error}</Alert>}
      {!detail ? (
        <Spinner className="size-6 text-slate-400" />
      ) : (
        <div className="space-y-5">
          <p className="text-sm text-slate-600">{detail.description}</p>

          <div>
            <h3 className="mb-2 text-sm font-semibold text-slate-900">Overrides</h3>
            {detail.rules.length === 0 ? (
              <p className="text-sm text-slate-500">No overrides.</p>
            ) : (
              <ul className="divide-y divide-slate-100 text-sm">
                {detail.rules.map((rule) => (
                  <li key={rule.id} className="flex items-center justify-between py-2">
                    <span>
                      <Badge>{rule.scope}</Badge>{' '}
                      <span className="font-mono text-xs">{rule.scopeRef}</span>{' '}
                      <Badge tone={rule.enabled ? 'success' : 'danger'}>
                        {rule.enabled ? 'on' : 'off'}
                      </Badge>
                    </span>
                    <Button variant="secondary" onClick={() => void removeRule(rule.id)}>
                      Remove
                    </Button>
                  </li>
                ))}
              </ul>
            )}
          </div>

          <div className="space-y-3 rounded-md border border-slate-200 p-3">
            <h3 className="text-sm font-semibold text-slate-900">Add override</h3>
            <div className="grid grid-cols-2 gap-3">
              <Field label="Scope">
                <Select value={scope} onChange={(e) => setScope(e.target.value as typeof scope)}>
                  <option value="org">Organisation</option>
                  <option value="plan">Plan</option>
                  <option value="user">User</option>
                </Select>
              </Field>
              <Field label="Id (org, user or plan)">
                <Input value={scopeRef} onChange={(e) => setScopeRef(e.target.value)} />
              </Field>
            </div>
            <Field label="Reason" required>
              <Input value={reason} maxLength={500} onChange={(e) => setReason(e.target.value)} />
            </Field>
            <div className="flex items-center justify-between">
              <Toggle checked={enabled} onChange={setEnabled} label="Override value" />
              <Button onClick={() => void addRule()} disabled={!scopeRef.trim() || !reason.trim()}>
                Save override
              </Button>
            </div>
          </div>

          <div>
            <h3 className="mb-2 text-sm font-semibold text-slate-900">History</h3>
            <ul className="space-y-1 text-xs text-slate-600">
              {detail.history.map((entry) => (
                <li key={entry.id}>
                  {new Date(entry.createdAt).toLocaleString()} · {entry.action} ·{' '}
                  {String(entry.metadata.reason ?? '')}
                </li>
              ))}
            </ul>
          </div>
        </div>
      )}
    </Modal>
  );
}
