'use client';

import { useEffect, useState } from 'react';
import Link from 'next/link';
import { ApiError, api } from '@/lib/api';
import { useAuth } from '@/lib/auth-context';
import { formatRelative } from '@/lib/format';
import {
  Alert,
  Button,
  Card,
  CardHeader,
  EmptyState,
  Field,
  Input,
  Modal,
  Spinner,
  StatusBadge,
} from '@/components/ui';
import type { CameraSource } from '@/lib/types';

export default function CamerasPage() {
  const { canManage } = useAuth();
  const [sources, setSources] = useState<CameraSource[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);

  const load = async () => {
    try {
      setSources(await api.get<CameraSource[]>('/sources'));
      setError(null);
    } catch (exception) {
      setError(
        exception instanceof Error ? exception.message : 'Could not load cameras.',
      );
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void load();
  }, []);

  if (loading) {
    return (
      <div className="grid place-items-center py-24">
        <Spinner className="size-8 text-slate-400" />
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <h1 className="text-xl font-semibold text-slate-900">Cameras</h1>
        {canManage && <Button onClick={() => setAdding(true)}>Add camera</Button>}
      </div>

      {error && <Alert tone="danger">{error}</Alert>}

      <Card>
        {sources.length === 0 ? (
          <EmptyState
            title="No cameras yet"
            description="VisionPilot works with the IP cameras you already have. Add an RTSP stream URL to begin."
            action={
              canManage ? (
                <Button onClick={() => setAdding(true)}>Add your first camera</Button>
              ) : undefined
            }
          />
        ) : (
          <ul className="divide-y divide-slate-100">
            {sources.map((source) => (
              <li key={source.id}>
                <Link
                  href={`/cameras/${source.id}`}
                  className="flex items-center justify-between gap-4 px-5 py-4 hover:bg-slate-50"
                >
                  <div className="min-w-0">
                    <div className="flex items-center gap-2.5">
                      <p className="truncate text-sm font-medium text-slate-900">
                        {source.name}
                      </p>
                      <StatusBadge status={source.status} />
                    </div>
                    <p className="mt-0.5 truncate text-xs text-slate-500">
                      {source.location ? `${source.location} · ` : ''}
                      {source.redactedUrl}
                    </p>
                    {source.lastErrorText && (
                      <p className="mt-1 truncate text-xs text-red-600">
                        {source.lastErrorText}
                      </p>
                    )}
                  </div>
                  <div className="shrink-0 text-right text-xs text-slate-500">
                    <p>
                      {source._count?.triggers ?? 0} trigger
                      {(source._count?.triggers ?? 0) === 1 ? '' : 's'}
                    </p>
                    <p className="mt-0.5">
                      {source.lastFrameAt
                        ? `Last frame ${formatRelative(source.lastFrameAt)}`
                        : 'No frames yet'}
                    </p>
                  </div>
                </Link>
              </li>
            ))}
          </ul>
        )}
      </Card>

      <AddCameraModal
        open={adding}
        onClose={() => setAdding(false)}
        onCreated={() => {
          setAdding(false);
          void load();
        }}
      />
    </div>
  );
}

function AddCameraModal({
  open,
  onClose,
  onCreated,
}: {
  open: boolean;
  onClose: () => void;
  onCreated: () => void;
}) {
  const [name, setName] = useState('');
  const [location, setLocation] = useState('');
  const [streamUrl, setStreamUrl] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({});

  const submit = async () => {
    setBusy(true);
    setError(null);
    setFieldErrors({});
    try {
      await api.post('/sources', {
        name,
        location: location || undefined,
        kind: 'RTSP_DIRECT',
        streamUrl,
        timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
      });
      setName('');
      setLocation('');
      setStreamUrl('');
      onCreated();
    } catch (exception) {
      if (exception instanceof ApiError) {
        setError(exception.message);
        if (exception.fieldErrors) {
          setFieldErrors(
            Object.fromEntries(
              exception.fieldErrors.map((e) => [e.field, e.message]),
            ),
          );
        }
      } else {
        setError('Could not add the camera.');
      }
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal
      open={open}
      onClose={onClose}
      title="Add a camera"
      footer={
        <>
          <Button variant="secondary" onClick={onClose} disabled={busy}>
            Cancel
          </Button>
          <Button onClick={submit} loading={busy} disabled={!name || !streamUrl}>
            Add camera
          </Button>
        </>
      }
    >
      <div className="space-y-4">
        {error && <Alert tone="danger">{error}</Alert>}

        <Field label="Name" required error={fieldErrors.name}>
          <Input
            value={name}
            placeholder="Front gate"
            onChange={(event) => setName(event.target.value)}
          />
        </Field>

        <Field label="Location" error={fieldErrors.location}>
          <Input
            value={location}
            placeholder="Main entrance, north side"
            onChange={(event) => setLocation(event.target.value)}
          />
        </Field>

        <Field
          label="RTSP stream URL"
          required
          error={fieldErrors.streamUrl}
          hint="Credentials in the URL are encrypted at rest and never shown again."
        >
          <Input
            value={streamUrl}
            placeholder="rtsp://admin:password@10.0.0.64:554/Streaming/Channels/101"
            onChange={(event) => setStreamUrl(event.target.value)}
          />
        </Field>

        {/* The NAT limitation is stated up front — discovering it after a camera sits at
            PENDING forever is a far worse experience. */}
        <Alert tone="info">
          The stream must be reachable from the internet. For cameras on a private
          network, run the VisionPilot connector on site instead — it relays the feed out
          without exposing the camera.
        </Alert>
      </div>
    </Modal>
  );
}
