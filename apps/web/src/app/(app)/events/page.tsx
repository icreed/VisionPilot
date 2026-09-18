'use client';

import { useCallback, useEffect, useState } from 'react';
import Link from 'next/link';
import { useSearchParams } from 'next/navigation';
import { api } from '@/lib/api';
import { useLiveEvents } from '@/lib/use-live-events';
import { formatRelative } from '@/lib/format';
import {
  Alert,
  Badge,
  Button,
  Card,
  ConfidenceBar,
  EmptyState,
  Select,
  Spinner,
} from '@/components/ui';
import type { EventListItem, EventStatus } from '@/lib/types';

export default function EventsPage() {
  const searchParams = useSearchParams();
  const triggerId = searchParams.get('triggerId');
  const sourceId = searchParams.get('sourceId');

  const [events, setEvents] = useState<EventListItem[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [status, setStatus] = useState<EventStatus | ''>('');
  const [loading, setLoading] = useState(true);
  const [loadingMore, setLoadingMore] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const { events: liveEvents, connected } = useLiveEvents(30);

  const buildQuery = useCallback(
    (after?: string | null) => {
      const query = new URLSearchParams({ limit: '25' });
      if (triggerId) query.set('triggerId', triggerId);
      if (sourceId) query.set('sourceId', sourceId);
      if (status) query.set('status', status);
      if (after) query.set('cursor', after);
      return query.toString();
    },
    [triggerId, sourceId, status],
  );

  useEffect(() => {
    setLoading(true);
    const controller = new AbortController();

    (async () => {
      try {
        const page = await api.get<{
          items: EventListItem[];
          nextCursor: string | null;
        }>(`/events?${buildQuery()}`, controller.signal);
        setEvents(page.items);
        setCursor(page.nextCursor);
        setError(null);
      } catch (exception) {
        if (controller.signal.aborted) return;
        setError(
          exception instanceof Error ? exception.message : 'Could not load events.',
        );
      } finally {
        if (!controller.signal.aborted) setLoading(false);
      }
    })();

    return () => controller.abort();
  }, [buildQuery]);

  const loadMore = async () => {
    if (!cursor) return;
    setLoadingMore(true);
    try {
      const page = await api.get<{
        items: EventListItem[];
        nextCursor: string | null;
      }>(`/events?${buildQuery(cursor)}`);
      setEvents((current) => [...current, ...page.items]);
      setCursor(page.nextCursor);
    } catch (exception) {
      setError(
        exception instanceof Error ? exception.message : 'Could not load more events.',
      );
    } finally {
      setLoadingMore(false);
    }
  };

  // Live arrivals that are not in the fetched page yet. Shown as a banner rather than
  // spliced into the list, so the page does not reflow under someone who is reading it.
  const unseenLive = liveEvents.filter(
    (live) => !events.some((event) => event.id === live.id),
  );

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-xl font-semibold text-slate-900">Events</h1>
          <p className="mt-1 text-sm text-slate-500">
            Everything VisionPilot AI has flagged, newest first.
          </p>
        </div>
        <div className="flex items-center gap-3">
          <span className="flex items-center gap-2 text-xs text-slate-500">
            <span
              className={`size-2 rounded-full ${
                connected ? 'bg-emerald-500' : 'bg-slate-300'
              }`}
            />
            {connected ? 'Live' : 'Offline'}
          </span>
          <Select
            value={status}
            onChange={(event) => setStatus(event.target.value as EventStatus | '')}
            className="w-44"
          >
            <option value="">All statuses</option>
            <option value="CONFIRMED">Confirmed</option>
            <option value="SUPPRESSED">Suppressed by cooldown</option>
            <option value="DISMISSED">Dismissed</option>
          </Select>
        </div>
      </div>

      {(triggerId || sourceId) && (
        <Alert tone="info">
          Filtered to a single {triggerId ? 'trigger' : 'camera'}.{' '}
          <Link href="/events" className="font-medium underline underline-offset-2">
            Show all events
          </Link>
        </Alert>
      )}

      {error && <Alert tone="danger">{error}</Alert>}

      {unseenLive.length > 0 && (
        <button
          type="button"
          onClick={() => window.location.reload()}
          className="w-full rounded-lg border border-blue-200 bg-blue-50 px-4 py-2.5 text-sm font-medium text-blue-900 hover:bg-blue-100"
        >
          {unseenLive.length} new event{unseenLive.length > 1 ? 's' : ''} — refresh to view
        </button>
      )}

      {loading ? (
        <div className="grid place-items-center py-24">
          <Spinner className="size-8 text-slate-400" />
        </div>
      ) : events.length === 0 ? (
        <Card>
          <EmptyState
            title="No events"
            description="Nothing has matched your triggers yet. That is usually good news."
          />
        </Card>
      ) : (
        <>
          <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
            {events.map((event) => (
              <EventCard key={event.id} event={event} />
            ))}
          </div>

          {cursor && (
            <div className="flex justify-center">
              <Button variant="secondary" onClick={loadMore} loading={loadingMore}>
                Load more
              </Button>
            </div>
          )}
        </>
      )}
    </div>
  );
}

function EventCard({ event }: { event: EventListItem }) {
  return (
    <Link href={`/events/${event.id}`} className="group block">
      <Card className="overflow-hidden transition-shadow group-hover:shadow-md">
        <div className="relative aspect-video bg-slate-900">
          {event.thumbnailUrl ? (
            // Plain img: signed URLs expire, and Next's optimiser would cache them past
            // that point and serve broken images.
            // eslint-disable-next-line @next/next/no-img-element
            <img
              src={event.thumbnailUrl}
              alt={event.summary}
              className="size-full object-cover"
              loading="lazy"
            />
          ) : (
            <div className="grid size-full place-items-center text-xs text-slate-500">
              No snapshot
            </div>
          )}

          <div className="absolute top-2 left-2 flex gap-1.5">
            {event.status === 'SUPPRESSED' && <Badge tone="warning">cooldown</Badge>}
            {event.status === 'DISMISSED' && <Badge tone="neutral">dismissed</Badge>}
            {event.hasClip && <Badge tone="info">clip</Badge>}
            {event.clipPending && <Badge tone="neutral">clip…</Badge>}
          </div>
        </div>

        <div className="px-4 py-3">
          <p className="text-sm font-medium text-slate-900 group-hover:text-blue-600">
            {event.summary}
          </p>
          <p className="mt-1 truncate text-xs text-slate-500">
            {event.source.name} · {event.trigger.presetLabel}
          </p>
          <div className="mt-2.5 flex items-center justify-between">
            <ConfidenceBar value={event.confidence} />
            <span className="text-xs text-slate-400">
              {formatRelative(event.capturedAt)}
            </span>
          </div>
        </div>
      </Card>
    </Link>
  );
}
