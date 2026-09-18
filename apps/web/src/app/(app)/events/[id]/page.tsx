'use client';

import { useCallback, useEffect, useState } from 'react';
import Link from 'next/link';
import { useParams } from 'next/navigation';
import { api } from '@/lib/api';
import { formatDateTime, formatConfidence } from '@/lib/format';
import {
  Alert,
  Badge,
  Button,
  Card,
  CardHeader,
  ConfidenceBar,
  Spinner,
  StatusBadge,
  Textarea,
  TierBadge,
} from '@/components/ui';
import type { EventDetail } from '@/lib/types';

export default function EventDetailPage() {
  const params = useParams<{ id: string }>();
  const [event, setEvent] = useState<EventDetail | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      setEvent(await api.get<EventDetail>(`/events/${params.id}`));
      setError(null);
    } catch (exception) {
      setError(
        exception instanceof Error ? exception.message : 'Could not load the event.',
      );
    } finally {
      setLoading(false);
    }
  }, [params.id]);

  useEffect(() => {
    void load();
  }, [load]);

  if (loading) {
    return (
      <div className="grid place-items-center py-24">
        <Spinner className="size-8 text-slate-400" />
      </div>
    );
  }

  if (!event) {
    return <Alert tone="danger">{error ?? 'Event not found.'}</Alert>;
  }

  const clip = event.media.find((m) => m.kind === 'CLIP');
  const still =
    event.media.find((m) => m.kind === 'FRAME' && m.url) ??
    event.media.find((m) => m.kind === 'THUMBNAIL' && m.url);

  return (
    <div className="space-y-6">
      <div>
        <Link href="/events" className="text-sm text-slate-500 hover:text-slate-700">
          ← Events
        </Link>
        <div className="mt-2 flex flex-wrap items-start justify-between gap-4">
          <div>
            <div className="flex flex-wrap items-center gap-2.5">
              <h1 className="text-xl font-semibold text-slate-900">{event.summary}</h1>
              <StatusBadge status={event.status} />
            </div>
            <p className="mt-1 text-sm text-slate-500">
              {event.presetLabel} · {event.source.name} ·{' '}
              {formatDateTime(event.capturedAt, event.source.timezone)}
            </p>
          </div>
          <ConfidenceBar value={event.confidence} />
        </div>
      </div>

      {error && <Alert tone="danger">{error}</Alert>}

      {event.status === 'SUPPRESSED' && (
        <Alert tone="warning">
          This match was real but fell inside the trigger&apos;s cooldown window, so no
          alert was sent. Shorten the cooldown if you need every occurrence.
        </Alert>
      )}

      <div className="grid gap-6 lg:grid-cols-3">
        <div className="space-y-6 lg:col-span-2">
          <Card className="overflow-hidden">
            {clip?.status === 'READY' && clip.url ? (
              <video
                src={clip.url}
                controls
                playsInline
                poster={still?.url ?? undefined}
                className="aspect-video w-full bg-slate-900"
              />
            ) : still?.url ? (
              <div className="relative">
                {/* eslint-disable-next-line @next/next/no-img-element */}
                <img
                  src={still.url}
                  alt={event.summary}
                  className="aspect-video w-full bg-slate-900 object-contain"
                />
                {clip?.status === 'PENDING' && (
                  <div className="absolute inset-x-0 bottom-0 bg-slate-900/80 px-4 py-2 text-center text-xs text-white">
                    Clip is still being prepared…
                  </div>
                )}
                {clip?.status === 'FAILED' && (
                  <div className="absolute inset-x-0 bottom-0 bg-red-900/80 px-4 py-2 text-center text-xs text-white">
                    Clip unavailable: {clip.failReason ?? 'extraction failed'}
                  </div>
                )}
              </div>
            ) : (
              <div className="grid aspect-video place-items-center bg-slate-900 text-sm text-slate-400">
                No media for this event
              </div>
            )}
          </Card>

          <FeedbackPanel event={event} onSubmitted={load} />

          <Card>
            <CardHeader
              title="Notifications"
              description="Every delivery attempt for this event."
            />
            {event.deliveries.length === 0 ? (
              <p className="px-5 py-6 text-sm text-slate-500">
                No notifications were sent.
              </p>
            ) : (
              <ul className="divide-y divide-slate-100">
                {event.deliveries.map((delivery) => (
                  <li
                    key={delivery.id}
                    className="flex flex-wrap items-center justify-between gap-3 px-5 py-3"
                  >
                    <div className="min-w-0">
                      <div className="flex items-center gap-2">
                        <span className="text-sm text-slate-800">
                          {delivery.triggerAction.type.toLowerCase()}
                        </span>
                        <TierBadge tier={delivery.triggerAction.tier} />
                      </div>
                      <p className="mt-0.5 truncate text-xs text-slate-500">
                        {delivery.target}
                        {delivery.attempts > 1 && ` · ${delivery.attempts} attempts`}
                      </p>
                      {delivery.error && (
                        <p className="mt-0.5 text-xs text-red-600">{delivery.error}</p>
                      )}
                      {delivery.confirmedBy && (
                        <p className="mt-0.5 text-xs text-slate-500">
                          Authorised by{' '}
                          {delivery.confirmedBy.name ?? delivery.confirmedBy.email}
                        </p>
                      )}
                    </div>
                    <div className="text-right">
                      <StatusBadge status={delivery.status} />
                      {delivery.ackedAt && (
                        <p className="mt-1 text-xs text-emerald-700">Acknowledged</p>
                      )}
                    </div>
                  </li>
                ))}
              </ul>
            )}
          </Card>
        </div>

        <div className="space-y-6">
          <Card>
            <CardHeader title="Details" />
            <dl className="divide-y divide-slate-100 text-sm">
              {[
                ['Trigger', event.trigger.name],
                ['Camera', event.source.name],
                ['Confidence', formatConfidence(event.confidence)],
                ['Analysis depth', describeStage(event.stage)],
                ['Captured', formatDateTime(event.capturedAt, event.source.timezone)],
                ['Detected', formatDateTime(event.detectedAt, event.source.timezone)],
              ].map(([label, value]) => (
                <div key={label} className="flex justify-between gap-3 px-5 py-2.5">
                  <dt className="shrink-0 text-slate-500">{label}</dt>
                  <dd className="text-right text-slate-800">{value}</dd>
                </div>
              ))}
            </dl>
          </Card>

          {event.trigger.contextPrompt && (
            <Card>
              <CardHeader title="Your added context" />
              <p className="px-5 py-4 text-sm text-slate-700 italic">
                “{event.trigger.contextPrompt}”
              </p>
            </Card>
          )}

          <Card>
            <CardHeader title="Analysis" />
            <div className="px-5 py-4">
              {/* Note the absence of any model name here: users only ever see the
                  platform's own agent identity. The binding behind it is admin-only. */}
              <p className="text-sm text-slate-700">
                Analysed by <strong>VisionPilot AI</strong>
                {event.modelBinding
                  ? ` (revision ${event.modelBinding.version})`
                  : ''}
                .
              </p>
              <DetectionSummary detections={event.detections} />
            </div>
          </Card>
        </div>
      </div>
    </div>
  );
}

function describeStage(stage: string): string {
  switch (stage) {
    case 'STAGE_0_MOTION':
      return 'Motion only';
    case 'STAGE_1_DETECT':
      return 'Object detection';
    case 'STAGE_2_SPECIALIST':
      return 'Posture analysis';
    case 'STAGE_3_VLM':
      return 'Full scene review';
    default:
      return stage;
  }
}

/** Human-readable gist of the raw stage output, with the JSON available underneath. */
function DetectionSummary({ detections }: { detections: Record<string, unknown> }) {
  const boxes = Array.isArray(detections.detections)
    ? (detections.detections as { label: string }[])
    : [];
  const poses = Array.isArray(detections.poses) ? detections.poses : [];
  const vlm = detections.vlm as { explanation?: string } | null | undefined;
  const errors = Array.isArray(detections.errors)
    ? (detections.errors as string[])
    : [];

  const counts = new Map<string, number>();
  for (const box of boxes) counts.set(box.label, (counts.get(box.label) ?? 0) + 1);

  return (
    <div className="mt-3 space-y-2.5 text-sm">
      {counts.size > 0 && (
        <p className="text-slate-700">
          Detected:{' '}
          {[...counts.entries()].map(([label, count]) => `${count} × ${label}`).join(', ')}
        </p>
      )}
      {poses.length > 0 && (
        <p className="text-slate-700">
          Posture analysed for {poses.length} {poses.length === 1 ? 'person' : 'people'}
        </p>
      )}
      {vlm?.explanation && (
        <p className="text-slate-700">Assessment: {vlm.explanation}</p>
      )}
      {errors.length > 0 && (
        <Alert tone="warning">
          Partial analysis: {errors.join('; ')}. The detection above is still valid.
        </Alert>
      )}
      <details className="mt-2">
        <summary className="cursor-pointer text-xs text-slate-500 hover:text-slate-700">
          Raw analysis data
        </summary>
        <pre className="mt-2 max-h-64 overflow-auto rounded-md bg-slate-50 p-3 text-xs text-slate-700">
          {JSON.stringify(detections, null, 2)}
        </pre>
      </details>
    </div>
  );
}

/**
 * True/false-positive feedback.
 *
 * Worth prominent placement: this is the only source of labelled data for the per-preset
 * fine-tuning described in the architecture doc, and clips age out with retention, so a
 * verdict not captured now can never be recovered.
 */
function FeedbackPanel({
  event,
  onSubmitted,
}: {
  event: EventDetail;
  onSubmitted: () => void;
}) {
  const [note, setNote] = useState('');
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const existing = event.feedback[0];

  const submit = async (verdict: 'TRUE_POSITIVE' | 'FALSE_POSITIVE') => {
    setBusy(verdict);
    setError(null);
    try {
      await api.post(`/events/${event.id}/feedback`, {
        verdict,
        note: note.trim() || undefined,
      });
      setNote('');
      onSubmitted();
    } catch (exception) {
      setError(
        exception instanceof Error ? exception.message : 'Could not save feedback.',
      );
    } finally {
      setBusy(null);
    }
  };

  return (
    <Card>
      <CardHeader
        title="Was this useful?"
        description="Your answer tunes detection accuracy for this trigger."
      />
      <div className="space-y-3 px-5 py-4">
        {error && <Alert tone="danger">{error}</Alert>}

        {existing && (
          <div className="flex items-center gap-2">
            <Badge
              tone={existing.verdict === 'FALSE_POSITIVE' ? 'danger' : 'success'}
            >
              {existing.verdict === 'FALSE_POSITIVE'
                ? 'Marked false alarm'
                : 'Marked correct'}
            </Badge>
            <span className="text-xs text-slate-500">
              by {existing.user.name ?? existing.user.email}
            </span>
          </div>
        )}

        <Textarea
          value={note}
          placeholder="Optional: what made this right or wrong?"
          onChange={(input) => setNote(input.target.value)}
          className="min-h-16"
        />

        <div className="flex gap-2">
          <Button
            variant="secondary"
            loading={busy === 'TRUE_POSITIVE'}
            onClick={() => submit('TRUE_POSITIVE')}
          >
            Correct detection
          </Button>
          <Button
            variant="secondary"
            loading={busy === 'FALSE_POSITIVE'}
            onClick={() => submit('FALSE_POSITIVE')}
            className="text-red-600"
          >
            False alarm
          </Button>
        </div>
      </div>
    </Card>
  );
}
