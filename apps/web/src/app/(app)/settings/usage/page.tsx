'use client';

import { useCallback, useEffect, useState } from 'react';
import { api } from '@/lib/api';
import { useAuth } from '@/lib/auth-context';
import { FlagGate } from '@/components/flag-gate';
import { Alert, Badge, Button, Card, CardHeader, Spinner } from '@/components/ui';
import type { Page, PlanInfo, PlanState, UsageSummary } from '@/lib/types';

function message(exception: unknown, fallback: string): string {
  return exception instanceof Error ? exception.message : fallback;
}

const LABELS: Record<string, string> = {
  cameras: 'Cameras',
  frames: 'Frames analysed',
  vlm_calls: 'AI review calls',
  actions: 'Actions sent',
  storage_bytes: 'Storage',
};

function format(metric: string, value: number): string {
  if (metric !== 'storage_bytes') return value.toLocaleString();
  return value >= 1e9 ? `${(value / 1e9).toFixed(1)} GB` : `${(value / 1e6).toFixed(0)} MB`;
}

export default function UsagePage() {
  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-xl font-semibold text-slate-900">Usage and plan</h1>
        <p className="mt-1 text-sm text-slate-500">
          What this organisation has used this month, and the plan it is on.
        </p>
      </div>
      <FlagGate flag="feature.metering">
        <UsageCard />
      </FlagGate>
      <FlagGate flag="feature.billing">
        <PlanCard />
      </FlagGate>
    </div>
  );
}

function UsageCard() {
  const [summary, setSummary] = useState<UsageSummary | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    api
      .get<UsageSummary>('/usage/summary')
      .then(setSummary)
      .catch((exception) => setError(message(exception, 'Could not load usage.')));
  }, []);

  if (error) return <Alert tone="danger">{error}</Alert>;
  if (!summary) return <Spinner />;
  const warned = summary.metrics.filter((m) => m.state !== 'ok');
  const actions = summary.metrics.find((m) => m.metric === 'actions');

  return (
    <Card>
      <CardHeader title={`Usage for ${summary.period}`} />
      <div className="space-y-3 p-4">
        {warned.map((m) => (
          <Alert key={m.metric} tone={m.state === 'blocked' ? 'danger' : 'warning'}>
            {m.state === 'blocked'
              ? `${LABELS[m.metric] ?? m.metric}: limit reached. Upgrade your plan to continue.`
              : `${LABELS[m.metric] ?? m.metric}: nearing the limit.`}
          </Alert>
        ))}
        <table className="w-full text-sm">
          <thead className="text-left text-slate-500">
            <tr>
              <th className="py-1">Metric</th>
              <th>Used</th>
              <th>Limit</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {summary.metrics.map((m) => (
              <tr key={m.metric} className="border-t border-slate-100">
                <td className="py-2">{LABELS[m.metric] ?? m.metric}</td>
                <td>{format(m.metric, m.used)}</td>
                <td>{m.limit === null ? 'No limit' : format(m.metric, m.limit)}</td>
                <td className="space-x-1">
                  {m.state === 'warn' && <Badge tone="warning">Near limit</Badge>}
                  {m.state === 'blocked' && <Badge tone="danger">Over limit</Badge>}
                  {m.limitSource === 'override' && <Badge tone="info">Custom limit</Badge>}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        {actions && Object.keys(actions.dimensions).length > 0 && (
          <p className="text-xs text-slate-500">
            Actions by channel:{' '}
            {Object.entries(actions.dimensions)
              .map(([channel, count]) => `${channel} ${count}`)
              .join(', ')}
          </p>
        )}
      </div>
    </Card>
  );
}

function PlanCard() {
  const { user } = useAuth();
  const canManage = user?.role === 'OWNER' || user?.role === 'ADMIN';
  const [plans, setPlans] = useState<PlanInfo[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [state, setState] = useState<PlanState | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async (next?: string) => {
    try {
      const params = new URLSearchParams({ limit: '50' });
      if (next) params.set('cursor', next);
      const page = await api.get<Page<PlanInfo>>(`/billing/plans?${params}`);
      setPlans((current) => (next ? [...current, ...page.items] : page.items));
      setCursor(page.nextCursor);
      setState(await api.get<PlanState>('/billing/state'));
    } catch (exception) {
      setError(message(exception, 'Could not load plans.'));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const go = async (path: string, body?: unknown) => {
    setBusy(true);
    setError(null);
    try {
      const { url } = await api.post<{ url: string }>(path, body);
      window.location.assign(url);
    } catch (exception) {
      setError(message(exception, 'Billing is unavailable right now.'));
      setBusy(false);
    }
  };

  return (
    <Card>
      <CardHeader title="Plan" />
      <div className="space-y-3 p-4">
        {error && <Alert tone="danger">{error}</Alert>}
        {state && (
          <p className="text-sm text-slate-700">
            Current plan: <strong>{state.planKey}</strong>{' '}
            {state.status !== 'active' && <Badge tone="warning">{state.status}</Badge>}
          </p>
        )}
        <p className="text-xs text-slate-500">
          Payment details are entered on the payment provider&apos;s page. VisionPilot never sees
          or stores card numbers.
        </p>
        <ul className="divide-y divide-slate-100">
          {plans.map((plan) => (
            <li key={plan.key} className="flex items-center justify-between gap-4 py-3 text-sm">
              <div>
                <div className="font-medium text-slate-900">{plan.name}</div>
                <div className="text-slate-500">
                  {plan.priceCents === 0
                    ? 'Free'
                    : `$${(plan.priceCents / 100).toFixed(0)} per month`}
                </div>
              </div>
              {canManage && plan.purchasable && plan.key !== state?.planKey && (
                <Button
                  disabled={busy}
                  onClick={() => go('/billing/checkout', { planKey: plan.key })}
                >
                  Choose {plan.name}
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
        {canManage && state?.hasCustomer && (
          <Button variant="secondary" disabled={busy} onClick={() => go('/billing/portal')}>
            Manage billing
          </Button>
        )}
      </div>
    </Card>
  );
}
