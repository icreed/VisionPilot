'use client';

import { useCallback, useEffect, useState } from 'react';
import Link from 'next/link';
import { useParams, useRouter } from 'next/navigation';
import { api } from '@/lib/api';
import { useAuth } from '@/lib/auth-context';
import { formatRelative } from '@/lib/format';
import {
  Alert,
  Badge,
  Button,
  Card,
  CardHeader,
  EmptyState,
  Spinner,
  StatusBadge,
} from '@/components/ui';
import { FlagGate } from '@/components/flag-gate';
import { ZoneEditor } from '@/components/zone-editor';
import type { CameraSource, EventListItem, Zone } from '@/lib/types';

interface SourceDetail extends CameraSource {
  zones: Zone[];
  triggers: { id: string; name: string; presetId: string; enabled: boolean }[];
}

export default function CameraDetailPage() {
  const params = useParams<{ id: string }>();
  const router = useRouter();
  const { canManage } = useAuth();

  const [source, setSource] = useState<SourceDetail | null>(null);
  const [latestFrame, setLatestFrame] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      const detail = await api.get<SourceDetail>(`/sources/${params.id}`);
      setSource(detail);

      // Reuse the newest event's snapshot as the zone-editor backdrop. Drawing zones
      // against the actual scene is far more accurate than against a blank grid, and this
      // avoids adding a live-preview pipeline to the MVP.
      const recent = await api.get<{ items: EventListItem[] }>(
        `/events?sourceId=${params.id}&limit=1`,
      );
      setLatestFrame(recent.items[0]?.thumbnailUrl ?? null);
      setError(null);
    } catch (exception) {
      setError(
        exception instanceof Error ? exception.message : 'Could not load the camera.',
      );
    } finally {
      setLoading(false);
    }
  }, [params.id]);

  useEffect(() => {
    void load();
  }, [load]);

  const createZone = async (name: string, polygon: { x: number; y: number }[]) => {
    await api.post(`/sources/${params.id}/zones`, { name, polygon });
    await load();
  };

  const deleteZone = async (zoneId: string) => {
    try {
      await api.delete(`/sources/${params.id}/zones/${zoneId}`);
      await load();
    } catch (exception) {
      // The API refuses to delete a zone a trigger depends on; show why.
      setError(
        exception instanceof Error ? exception.message : 'Could not delete the zone.',
      );
    }
  };

  const remove = async () => {
    if (
      !window.confirm(
        `Delete "${source?.name}"? Its triggers and event history will be removed too.`,
      )
    ) {
      return;
    }
    await api.delete(`/sources/${params.id}`);
    router.push('/cameras');
  };

  if (loading) {
    return (
      <div className="grid place-items-center py-24">
        <Spinner className="size-8 text-slate-400" />
      </div>
    );
  }

  if (!source) {
    return <Alert tone="danger">{error ?? 'Camera not found.'}</Alert>;
  }

  return (
    <div className="space-y-6">
      <div>
        <Link
          href="/cameras"
          className="text-sm text-slate-500 hover:text-slate-700"
        >
          ← Cameras
        </Link>
        <div className="mt-2 flex items-start justify-between gap-4">
          <div>
            <div className="flex items-center gap-3">
              <h1 className="text-xl font-semibold text-slate-900">{source.name}</h1>
              <StatusBadge status={source.status} />
            </div>
            <p className="mt-1 text-sm text-slate-500">
              {source.location ? `${source.location} · ` : ''}
              {source.redactedUrl}
            </p>
          </div>
          {canManage && (
            <Button variant="secondary" onClick={remove} className="text-red-600">
              Delete camera
            </Button>
          )}
        </div>
      </div>

      {error && <Alert tone="danger">{error}</Alert>}

      {source.status === 'ERROR' && source.lastErrorText && (
        <Alert tone="danger">
          <strong>Connection problem:</strong> {source.lastErrorText}
        </Alert>
      )}

      {source.status === 'PENDING' && (
        <Alert tone="info">
          Waiting for the first frame. If this persists, the stream URL may not be
          reachable from the internet — a camera on a private network needs the on-site
          connector.
        </Alert>
      )}

      <div className="grid gap-6 lg:grid-cols-3">
        <Card className="lg:col-span-2">
          <CardHeader
            title="Zones"
            description="Draw the areas that matter. Zones are stored proportionally, so they survive a resolution change."
          />
          <div className="px-5 py-4">
            <ZoneEditor
              zones={source.zones}
              backgroundUrl={latestFrame}
              aspectRatio={
                source.width && source.height
                  ? source.width / source.height
                  : 16 / 9
              }
              readOnly={!canManage}
              onCreate={canManage ? createZone : undefined}
              onDelete={canManage ? deleteZone : undefined}
            />
          </div>
        </Card>

        <div className="space-y-6">
          <FlagGate flag="feature.privacy_masking">
            {canManage && (
              <Card>
                <CardHeader title="Privacy" />
                <div className="px-5 py-4 text-sm">
                  <Link href={`/cameras/${source.id}/masks`} className="text-blue-700 hover:underline">
                    Edit privacy masks
                  </Link>
                </div>
              </Card>
            )}
          </FlagGate>
          <Card>
            <CardHeader title="Details" />
            <dl className="divide-y divide-slate-100 text-sm">
              {[
                ['Type', source.kind.replace(/_/g, ' ').toLowerCase()],
                [
                  'Resolution',
                  source.width && source.height
                    ? `${source.width} × ${source.height}`
                    : 'Unknown',
                ],
                ['Sample rate', `${source.sampleFps} fps`],
                ['Burst rate', `${source.burstFps} fps`],
                ['Time zone', source.timezone],
                [
                  'Last frame',
                  source.lastFrameAt ? formatRelative(source.lastFrameAt) : 'Never',
                ],
              ].map(([label, value]) => (
                <div key={label} className="flex justify-between gap-3 px-5 py-2.5">
                  <dt className="text-slate-500">{label}</dt>
                  <dd className="text-right text-slate-800">{value}</dd>
                </div>
              ))}
            </dl>
          </Card>

          <Card>
            <CardHeader
              title="Triggers"
              action={
                canManage ? (
                  <Link
                    href={`/triggers/new?sourceId=${source.id}`}
                    className="text-sm font-medium text-blue-600 hover:text-blue-700"
                  >
                    Add
                  </Link>
                ) : undefined
              }
            />
            {source.triggers.length === 0 ? (
              <EmptyState
                title="No triggers"
                description="This camera is connected but nothing is being watched for yet."
                action={
                  canManage ? (
                    <Link
                      href={`/triggers/new?sourceId=${source.id}`}
                      className="text-sm font-medium text-blue-600 hover:text-blue-700"
                    >
                      Create a trigger
                    </Link>
                  ) : undefined
                }
              />
            ) : (
              <ul className="divide-y divide-slate-100">
                {source.triggers.map((trigger) => (
                  <li
                    key={trigger.id}
                    className="flex items-center justify-between gap-3 px-5 py-2.5"
                  >
                    <Link
                      href={`/triggers/${trigger.id}`}
                      className="min-w-0 truncate text-sm text-slate-800 hover:text-blue-600"
                    >
                      {trigger.name}
                    </Link>
                    {!trigger.enabled && <Badge tone="neutral">paused</Badge>}
                  </li>
                ))}
              </ul>
            )}
          </Card>
        </div>
      </div>
    </div>
  );
}
