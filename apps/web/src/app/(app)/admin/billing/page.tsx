'use client';

import { useCallback, useEffect, useState } from 'react';
import { api } from '@/lib/api';
import { useAuth } from '@/lib/auth-context';
import { FlagGate } from '@/components/flag-gate';
import { Alert, Badge, Button, Card, CardHeader, Field, Input } from '@/components/ui';
import type {
  AdminPlan,
  BillingEventRow,
  MarginRow,
  Page,
  QuotaOverride,
  UsageSummary,
} from '@/lib/types';

const METRICS = ['cameras', 'frames', 'vlm_calls', 'actions', 'storage_bytes'];

function message(exception: unknown, fallback: string): string {
  return exception instanceof Error ? exception.message : fallback;
}

function dollars(micros: number): string {
  return `$${(micros / 1_000_000).toFixed(2)}`;
}

/** Platform-admin view of plans, per-org usage and overrides, billing events and cost. */
export default function AdminBillingPage() {
  const { isPlatformAdmin } = useAuth();
  if (!isPlatformAdmin) {
    return <Alert tone="danger">Platform administrator access required.</Alert>;
  }
  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-xl font-semibold text-slate-900">Plans, usage and cost</h1>
        <p className="mt-1 text-sm text-slate-500">
          Each section appears only while its feature flag is on.
        </p>
      </div>
      <FlagGate flag="feature.quotas">
        <PlansCard />
      </FlagGate>
      <FlagGate flag="feature.metering">
        <OrgUsageCard />
      </FlagGate>
      <FlagGate flag="feature.cost_tracking">
        <MarginCard />
      </FlagGate>
      <FlagGate flag="feature.billing">
        <EventsCard />
      </FlagGate>
    </div>
  );
}

function PlansCard() {
  const [plans, setPlans] = useState<AdminPlan[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [editing, setEditing] = useState<string | null>(null);
  const [limits, setLimits] = useState<Record<string, string>>({});
  const [reason, setReason] = useState('');
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async (next?: string) => {
    try {
      const params = new URLSearchParams({ limit: '50' });
      if (next) params.set('cursor', next);
      const page = await api.get<Page<AdminPlan>>(`/admin/plans?${params}`);
      setPlans((current) => (next ? [...current, ...page.items] : page.items));
      setCursor(page.nextCursor);
    } catch (exception) {
      setError(message(exception, 'Could not load plans.'));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const edit = (plan: AdminPlan) => {
    setEditing(plan.key);
    setReason('');
    setLimits(
      Object.fromEntries(METRICS.map((m) => [m, plan.limits[m] == null ? '' : String(plan.limits[m])])),
    );
  };

  const save = async (plan: AdminPlan) => {
    setError(null);
    const parsed: Record<string, number | null> = {};
    for (const metric of METRICS) {
      const raw = (limits[metric] ?? '').trim();
      if (raw !== '') parsed[metric] = Number(raw);
    }
    try {
      await api.put(`/admin/plans/${plan.key}`, {
        name: plan.name,
        priceCents: plan.priceCents,
        softThresholdPct: plan.softThresholdPct,
        processorPriceId: plan.processorPriceId,
        active: plan.active,
        limits: parsed,
        reason: reason.trim(),
      });
      setEditing(null);
      await load();
    } catch (exception) {
      setError(message(exception, 'Could not save the plan.'));
    }
  };

  return (
    <Card>
      <CardHeader title="Plans" />
      <div className="space-y-3 p-4">
        {error && <Alert tone="danger">{error}</Alert>}
        {plans.map((plan) => (
          <div key={plan.key} className="rounded border border-slate-200 p-3 text-sm">
            <div className="flex items-center justify-between">
              <div>
                <strong>{plan.name}</strong> <span className="text-slate-500">({plan.key})</span>{' '}
                ${(plan.priceCents / 100).toFixed(0)}/mo{' '}
                {!plan.active && <Badge tone="warning">inactive</Badge>}
              </div>
              {editing !== plan.key && (
                <Button variant="secondary" onClick={() => edit(plan)}>
                  Edit limits
                </Button>
              )}
            </div>
            {editing === plan.key ? (
              <div className="mt-3 space-y-2">
                {METRICS.map((metric) => (
                  <Field key={metric} label={`${metric} (blank = unlimited)`}>
                    <Input
                      value={limits[metric] ?? ''}
                      inputMode="numeric"
                      onChange={(e) => setLimits({ ...limits, [metric]: e.target.value })}
                    />
                  </Field>
                ))}
                <Field label="Reason">
                  <Input value={reason} onChange={(e) => setReason(e.target.value)} />
                </Field>
                <div className="flex gap-2">
                  <Button disabled={!reason.trim()} onClick={() => save(plan)}>
                    Save
                  </Button>
                  <Button variant="ghost" onClick={() => setEditing(null)}>
                    Cancel
                  </Button>
                </div>
              </div>
            ) : (
              <p className="mt-1 text-xs text-slate-500">
                {METRICS.map((m) => `${m}: ${plan.limits[m] ?? 'unlimited'}`).join(' · ')}
              </p>
            )}
          </div>
        ))}
        {cursor && (
          <Button variant="secondary" onClick={() => load(cursor)}>
            Load more
          </Button>
        )}
      </div>
    </Card>
  );
}

function OrgUsageCard() {
  const [orgId, setOrgId] = useState('');
  const [summary, setSummary] = useState<UsageSummary | null>(null);
  const [overrides, setOverrides] = useState<QuotaOverride[]>([]);
  const [metric, setMetric] = useState('cameras');
  const [value, setValue] = useState('');
  const [reason, setReason] = useState('');
  const [error, setError] = useState<string | null>(null);

  const lookup = async () => {
    setError(null);
    try {
      const id = orgId.trim();
      setSummary(await api.get<UsageSummary>(`/admin/orgs/${id}/usage`));
      try {
        const page = await api.get<Page<QuotaOverride>>(
          `/admin/orgs/${id}/quota-overrides?limit=200`,
        );
        setOverrides(page.items);
      } catch {
        setOverrides([]);
      }
    } catch (exception) {
      setSummary(null);
      setError(message(exception, 'Could not load the organisation.'));
    }
  };

  const apply = async () => {
    setError(null);
    try {
      await api.put(`/admin/orgs/${orgId.trim()}/quota-overrides/${metric}`, {
        limitValue: value.trim() === '' ? null : Number(value),
        reason: reason.trim(),
      });
      setReason('');
      await lookup();
    } catch (exception) {
      setError(message(exception, 'Could not set the override.'));
    }
  };

  const remove = async (target: string) => {
    try {
      await api.delete(`/admin/orgs/${orgId.trim()}/quota-overrides/${target}`);
      await lookup();
    } catch (exception) {
      setError(message(exception, 'Could not remove the override.'));
    }
  };

  return (
    <Card>
      <CardHeader title="Organisation usage and overrides" />
      <div className="space-y-3 p-4">
        {error && <Alert tone="danger">{error}</Alert>}
        <div className="flex gap-2">
          <Input
            placeholder="Organisation id"
            value={orgId}
            onChange={(e) => setOrgId(e.target.value)}
          />
          <Button onClick={lookup} disabled={!orgId.trim()}>
            Look up
          </Button>
        </div>
        {summary && (
          <>
            <p className="text-sm text-slate-700">
              Plan <strong>{summary.plan}</strong>, period {summary.period}
            </p>
            <ul className="text-sm">
              {summary.metrics.map((m) => (
                <li key={m.metric}>
                  {m.metric}: {m.used.toLocaleString()} / {m.limit ?? 'unlimited'}{' '}
                  {m.state !== 'ok' && (
                    <Badge tone={m.state === 'blocked' ? 'danger' : 'warning'}>{m.state}</Badge>
                  )}
                  {m.limitSource === 'override' && <Badge tone="info">override</Badge>}
                </li>
              ))}
            </ul>
            {overrides.map((o) => (
              <div key={o.id} className="flex items-center justify-between text-sm">
                <span>
                  {o.metric}: {o.limitValue ?? 'unlimited'}
                  {o.expiresAt ? ` until ${new Date(o.expiresAt).toLocaleDateString()}` : ''} (
                  {o.reason})
                </span>
                <Button variant="ghost" onClick={() => remove(o.metric)}>
                  Remove
                </Button>
              </div>
            ))}
            <div className="grid gap-2 sm:grid-cols-3">
              <Field label="Metric">
                <select
                  className="w-full rounded border border-slate-300 px-2 py-1.5 text-sm"
                  value={metric}
                  onChange={(e) => setMetric(e.target.value)}
                >
                  {METRICS.map((m) => (
                    <option key={m}>{m}</option>
                  ))}
                </select>
              </Field>
              <Field label="Limit (blank = unlimited)">
                <Input value={value} inputMode="numeric" onChange={(e) => setValue(e.target.value)} />
              </Field>
              <Field label="Reason">
                <Input value={reason} onChange={(e) => setReason(e.target.value)} />
              </Field>
            </div>
            <Button onClick={apply} disabled={!reason.trim()}>
              Set override
            </Button>
          </>
        )}
      </div>
    </Card>
  );
}

function MarginCard() {
  const [rows, setRows] = useState<MarginRow[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [period, setPeriod] = useState('');
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(
    async (next?: string) => {
      const params = new URLSearchParams({ limit: '50' });
      if (/^\d{6}$/.test(period)) params.set('period', period);
      if (next) params.set('cursor', next);
      try {
        const page = await api.get<Page<MarginRow>>(`/admin/cost/margin?${params}`);
        setRows((current) => (next ? [...current, ...page.items] : page.items));
        setCursor(page.nextCursor);
      } catch (exception) {
        setError(message(exception, 'Could not load the margin report.'));
      }
    },
    [period],
  );

  useEffect(() => {
    void load();
  }, [load]);

  return (
    <Card>
      <CardHeader title="Margin by organisation" />
      <div className="space-y-3 p-4">
        {error && <Alert tone="danger">{error}</Alert>}
        <Field label="Month (YYYYMM, blank = this month)">
          <Input value={period} onChange={(e) => setPeriod(e.target.value)} />
        </Field>
        <table className="w-full text-sm">
          <thead className="text-left text-slate-500">
            <tr>
              <th>Organisation</th>
              <th>Plan</th>
              <th>Revenue</th>
              <th>Model cost</th>
              <th>Margin</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.orgId} className="border-t border-slate-100">
                <td className="py-1">{r.orgName}</td>
                <td>{r.plan}</td>
                <td>{dollars(r.revenueMicros)}</td>
                <td>{dollars(r.costMicros)}</td>
                <td className={r.marginMicros < 0 ? 'text-red-600' : ''}>{dollars(r.marginMicros)}</td>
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

function EventsCard() {
  const [rows, setRows] = useState<BillingEventRow[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async (next?: string) => {
    const params = new URLSearchParams({ limit: '50' });
    if (next) params.set('cursor', next);
    try {
      const page = await api.get<Page<BillingEventRow>>(`/admin/billing/events?${params}`);
      setRows((current) => (next ? [...current, ...page.items] : page.items));
      setCursor(page.nextCursor);
    } catch (exception) {
      setError(message(exception, 'Could not load billing events.'));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  return (
    <Card>
      <CardHeader title="Billing webhook events" />
      <div className="space-y-3 p-4">
        {error && <Alert tone="danger">{error}</Alert>}
        <ul className="divide-y divide-slate-100 text-sm">
          {rows.map((e) => (
            <li key={e.id} className="flex justify-between py-1">
              <span>
                {e.type} <span className="text-slate-500">{e.orgId ?? 'no org'}</span>
              </span>
              <span>
                <Badge tone={e.outcome === 'applied' ? 'success' : 'neutral'}>{e.outcome}</Badge>{' '}
                {new Date(e.receivedAt).toLocaleString()}
              </span>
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
