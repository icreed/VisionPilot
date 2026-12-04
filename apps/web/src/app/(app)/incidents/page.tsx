'use client';

import { useCallback, useEffect, useState } from 'react';
import { api } from '@/lib/api';
import { useAuth } from '@/lib/auth-context';
import { formatDateTime } from '@/lib/format';
import { FlagGate } from '@/components/flag-gate';
import { Alert, Badge, Button, Card, EmptyState, Spinner } from '@/components/ui';
import type { Incident, Page, TimelineItem } from '@/lib/types';

const PAGE_SIZE = 50;

export default function IncidentsPage() {
  return (
    <FlagGate
      flag="feature.incidents"
      loadingFallback={
        <div className="grid place-items-center py-24">
          <Spinner className="size-8 text-slate-400" />
        </div>
      }
      fallback={<Alert tone="warning">Incidents are not enabled for this account.</Alert>}
    >
      <IncidentsView />
    </FlagGate>
  );
}

function errorText(exception: unknown, fallback: string): string {
  return exception instanceof Error ? exception.message : fallback;
}

function detailText(detail: Record<string, unknown>): string {
  return Object.entries(detail)
    .filter(([key, value]) => value !== null && value !== undefined && !key.endsWith('Id'))
    .map(([key, value]) => `${key}: ${String(value)}`)
    .join(' · ');
}

function Timeline({ incident, onChanged }: { incident: Incident; onChanged: (i: Incident) => void }) {
  const { canManage } = useAuth();
  const [items, setItems] = useState<TimelineItem[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const id = incident.id;

  const load = useCallback(
    async (after: string | null) => {
      const query = new URLSearchParams({ limit: String(PAGE_SIZE) });
      if (after) query.set('cursor', after);
      setLoading(true);
      try {
        const page = await api.get<Page<TimelineItem>>(`/incidents/${id}/timeline?${query.toString()}`);
        setItems((current) => (after ? [...current, ...page.items] : page.items));
        setCursor(page.nextCursor);
        setError(null);
      } catch (e) {
        setError(errorText(e, 'Could not load the timeline.'));
      } finally {
        setLoading(false);
      }
    },
    [id],
  );

  useEffect(() => {
    setItems([]);
    setCursor(null);
    void load(null);
  }, [load]);

  const act = async (path: string, body?: unknown) => {
    setBusy(true);
    try {
      onChanged(await api.post<Incident>(`/incidents/${id}/${path}`, body));
      setError(null);
    } catch (e) {
      setError(errorText(e, 'That did not work.'));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-4">
      {error && <Alert tone="danger">{error}</Alert>}
      <Card>
        <div className="space-y-2 p-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 className="text-sm font-semibold text-slate-900">Summary</h2>
            {incident.summaryIsSuggestion && <Badge tone="warning">suggestion, not reviewed</Badge>}
          </div>
          {incident.summary ? (
            <p className="text-sm text-slate-700">{incident.summary}</p>
          ) : (
            <p className="text-sm text-slate-500">No summary yet.</p>
          )}
          {incident.warnings.map((w) => (
            <Alert key={w} tone="warning">
              {w}
            </Alert>
          ))}
          {canManage && (
            <div className="flex flex-wrap gap-2">
              <Button variant="secondary" disabled={busy} onClick={() => void act('summary')}>
                Suggest a summary
              </Button>
              {incident.summaryStatus === 'suggested' && (
                <>
                  <Button
                    disabled={busy}
                    onClick={() => void act('summary/decision', { accept: true })}
                  >
                    Accept
                  </Button>
                  <Button
                    variant="secondary"
                    disabled={busy}
                    onClick={() => void act('summary/decision', { accept: false })}
                  >
                    Reject
                  </Button>
                </>
              )}
            </div>
          )}
        </div>
      </Card>
      <Card>
        {items.length === 0 && !loading ? (
          <EmptyState title="Nothing recorded yet" description="Add events to build a timeline." />
        ) : (
          <ol className="divide-y divide-slate-100">
            {items.map((item) => (
              <li key={item.id} className="px-4 py-3 sm:px-5">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <p className="text-sm font-medium text-slate-900">{item.title}</p>
                  <span className="text-xs text-slate-500">{formatDateTime(item.at)}</span>
                </div>
                <p className="mt-0.5 break-words text-xs text-slate-500">{detailText(item.detail)}</p>
              </li>
            ))}
          </ol>
        )}
        {loading && (
          <div className="grid place-items-center py-4">
            <Spinner className="size-5 text-slate-400" />
          </div>
        )}
        {cursor && !loading && (
          <div className="p-3">
            <Button variant="secondary" onClick={() => void load(cursor)}>
              Load more
            </Button>
          </div>
        )}
      </Card>
    </div>
  );
}

function IncidentsView() {
  const [items, setItems] = useState<Incident[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);

  const load = useCallback(async (after: string | null) => {
    const query = new URLSearchParams({ limit: '25' });
    if (after) query.set('cursor', after);
    try {
      const page = await api.get<Page<Incident>>(`/incidents?${query.toString()}`);
      setItems((current) => (after ? [...current, ...page.items] : page.items));
      setCursor(page.nextCursor);
      setError(null);
    } catch (e) {
      setError(errorText(e, 'Could not load incidents.'));
    }
  }, []);

  useEffect(() => {
    void load(null).finally(() => setLoading(false));
  }, [load]);

  const selected = items.find((i) => i.id === selectedId) ?? null;

  if (loading) {
    return (
      <div className="grid place-items-center py-24">
        <Spinner className="size-8 text-slate-400" />
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-xl font-semibold text-slate-900">Incidents</h1>
        <p className="mt-1 text-sm text-slate-500">
          Events grouped into one view with detections, frames, notifications, acknowledgements and
          device commands in time order. Summaries are suggestions for a person to review.
        </p>
      </div>
      {error && <Alert tone="danger">{error}</Alert>}
      <div className="grid gap-6 lg:grid-cols-[18rem_1fr]">
        <Card>
          {items.length === 0 ? (
            <EmptyState title="No incidents" description="An admin groups events into an incident." />
          ) : (
            <ul className="divide-y divide-slate-100">
              {items.map((incident) => (
                <li key={incident.id}>
                  <button
                    type="button"
                    onClick={() => setSelectedId(incident.id)}
                    className={`block w-full px-4 py-3 text-left hover:bg-slate-50 ${
                      incident.id === selectedId ? 'bg-slate-50' : ''
                    }`}
                  >
                    <p className="truncate text-sm font-medium text-slate-900">{incident.title}</p>
                    <p className="mt-0.5 text-xs text-slate-500">
                      {incident.status} · {incident.eventCount} event(s) ·{' '}
                      {formatDateTime(incident.openedAt)}
                    </p>
                  </button>
                </li>
              ))}
            </ul>
          )}
          {cursor && (
            <div className="p-3">
              <Button variant="secondary" onClick={() => void load(cursor)}>
                Load more
              </Button>
            </div>
          )}
        </Card>
        {selected ? (
          <Timeline
            key={selected.id}
            incident={selected}
            onChanged={(updated) =>
              setItems((current) => current.map((i) => (i.id === updated.id ? updated : i)))
            }
          />
        ) : (
          <Alert tone="info">Select an incident to see its timeline.</Alert>
        )}
      </div>
    </div>
  );
}
