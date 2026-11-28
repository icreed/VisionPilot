'use client';

import { useEffect, useState } from 'react';
import Link from 'next/link';
import { api } from '@/lib/api';
import { useLiveEvents } from '@/lib/use-live-events';
import { formatConfidence, formatRelative } from '@/lib/format';
import {
  Alert,
  Badge,
  Card,
  CardHeader,
  ConfidenceBar,
  EmptyState,
  Spinner,
  Stat,
  StatusBadge,
} from '@/components/ui';
import type { CameraSource, EventStats, Trigger } from '@/lib/types';

export default function DashboardPage() {
  const [stats, setStats] = useState<EventStats | null>(null);
  const [sources, setSources] = useState<CameraSource[]>([]);
  const [triggers, setTriggers] = useState<Trigger[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const { events: liveEvents, connected } = useLiveEvents(15);

  useEffect(() => {
    const controller = new AbortController();

    (async () => {
      try {
        const [statsData, sourcesData, triggersData] = await Promise.all([
          api.get<EventStats>('/events/stats?days=7', controller.signal),
          api.get<{ items: CameraSource[] }>('/sources', controller.signal),
          api.get<{ items: Trigger[] }>('/triggers', controller.signal),
        ]);
        setStats(statsData);
        setSources(sourcesData.items);
        setTriggers(triggersData.items);
      } catch (exception) {
        if (controller.signal.aborted) return;
        setError(
          exception instanceof Error ? exception.message : 'Could not load the dashboard.',
        );
      } finally {
        if (!controller.signal.aborted) setLoading(false);
      }
    })();

    return () => controller.abort();
  }, []);

  if (loading) {
    return (
      <div className="grid place-items-center py-24">
        <Spinner className="size-8 text-slate-400" />
      </div>
    );
  }

  const online = sources.filter((s) => s.status === 'ONLINE').length;
  const faulty = sources.filter(
    (s) => s.status === 'ERROR' || s.status === 'OFFLINE',
  );
  const activeTriggers = triggers.filter((t) => t.enabled).length;
  const triggersWithoutActions = triggers.filter(
    (t) => t.enabled && t.actions.length === 0,
  );

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h1 className="text-xl font-semibold text-slate-900">Dashboard</h1>
        <span className="flex items-center gap-2 text-xs text-slate-500">
          <span
            className={`size-2 rounded-full ${
              connected ? 'bg-emerald-500' : 'bg-slate-300'
            }`}
          />
          {connected ? 'Live' : 'Reconnecting…'}
        </span>
      </div>

      {error && <Alert tone="danger">{error}</Alert>}

      {/* Actionable problems first, before the vanity numbers. */}
      {faulty.length > 0 && (
        <Alert tone="danger">
          {faulty.length} camera{faulty.length > 1 ? 's are' : ' is'} not reporting:{' '}
          {faulty.map((s) => s.name).join(', ')}.{' '}
          <Link href="/cameras" className="font-medium underline underline-offset-2">
            Check cameras
          </Link>
        </Alert>
      )}

      {triggersWithoutActions.length > 0 && (
        <Alert tone="warning">
          {triggersWithoutActions.length} active trigger
          {triggersWithoutActions.length > 1 ? 's have' : ' has'} no actions, so matches
          are recorded but nobody is notified.{' '}
          <Link href="/triggers" className="font-medium underline underline-offset-2">
            Review triggers
          </Link>
        </Alert>
      )}

      <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
        <Stat
          label="Cameras online"
          value={`${online}/${sources.length}`}
          hint={sources.length === 0 ? 'No cameras connected yet' : undefined}
        />
        <Stat label="Active triggers" value={activeTriggers} />
        <Stat
          label="Events (7 days)"
          value={stats?.total ?? 0}
          hint={
            stats?.byStatus.SUPPRESSED
              ? `${stats.byStatus.SUPPRESSED} suppressed by cooldown`
              : undefined
          }
        />
        <Stat
          label="Estimated precision"
          value={
            stats?.precisionEstimate === null || stats?.precisionEstimate === undefined
              ? '—'
              : formatConfidence(stats.precisionEstimate)
          }
          hint={
            stats?.falsePositives
              ? `${stats.falsePositives} marked false`
              : 'Mark false alarms to track this'
          }
        />
      </div>

      <div className="grid gap-6 lg:grid-cols-3">
        <Card className="lg:col-span-2">
          <CardHeader
            title="Live feed"
            description="Events appear here the moment VisionPilot AI confirms a match."
            action={
              <Link
                href="/events"
                className="text-sm font-medium text-blue-600 hover:text-blue-700"
              >
                View all
              </Link>
            }
          />
          {liveEvents.length === 0 ? (
            <EmptyState
              title="Nothing yet"
              description={
                sources.length === 0
                  ? 'Connect a camera and create a trigger to start monitoring.'
                  : 'Monitoring is running. Confirmed detections will stream in here.'
              }
            />
          ) : (
            <ul className="divide-y divide-slate-100">
              {liveEvents.map((event) => (
                <li key={event.id}>
                  <Link
                    href={`/events/${event.id}`}
                    className="flex flex-wrap items-center justify-between gap-2 px-4 py-3 sm:flex-nowrap sm:gap-4 sm:px-5 hover:bg-slate-50"
                  >
                    <div className="min-w-0">
                      <p className="truncate text-sm font-medium text-slate-900">
                        {event.summary}
                      </p>
                      <p className="mt-0.5 truncate text-xs text-slate-500">
                        {event.sourceName} · {event.triggerName} ·{' '}
                        {formatRelative(event.capturedAt)}
                      </p>
                    </div>
                    <div className="flex shrink-0 items-center gap-3">
                      <ConfidenceBar value={event.confidence} />
                      {event.status === 'SUPPRESSED' && (
                        <Badge tone="warning">cooldown</Badge>
                      )}
                    </div>
                  </Link>
                </li>
              ))}
            </ul>
          )}
        </Card>

        <div className="space-y-6">
          <Card>
            <CardHeader title="Cameras" />
            {sources.length === 0 ? (
              <EmptyState
                title="No cameras"
                description="Add an RTSP camera to begin."
                action={
                  <Link
                    href="/cameras"
                    className="text-sm font-medium text-blue-600 hover:text-blue-700"
                  >
                    Add a camera
                  </Link>
                }
              />
            ) : (
              <ul className="divide-y divide-slate-100">
                {sources.slice(0, 6).map((source) => (
                  <li
                    key={source.id}
                    className="flex items-center justify-between gap-3 px-5 py-2.5"
                  >
                    <Link
                      href={`/cameras/${source.id}`}
                      className="min-w-0 truncate text-sm text-slate-800 hover:text-blue-600"
                    >
                      {source.name}
                    </Link>
                    <StatusBadge status={source.status} />
                  </li>
                ))}
              </ul>
            )}
          </Card>

          {stats && stats.topTriggers.length > 0 && (
            <Card>
              <CardHeader
                title="Busiest triggers"
                description="A trigger far ahead of the rest usually needs tuning."
              />
              <ul className="divide-y divide-slate-100">
                {stats.topTriggers.slice(0, 5).map((entry) => (
                  <li
                    key={entry.triggerId}
                    className="flex items-center justify-between gap-3 px-5 py-2.5"
                  >
                    <Link
                      href={`/triggers/${entry.triggerId}`}
                      className="min-w-0 truncate text-sm text-slate-800 hover:text-blue-600"
                    >
                      {entry.name}
                    </Link>
                    <span className="text-sm tabular-nums text-slate-500">
                      {entry.count}
                    </span>
                  </li>
                ))}
              </ul>
            </Card>
          )}
        </div>
      </div>
    </div>
  );
}
