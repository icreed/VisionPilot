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
import { useFlag } from '@/lib/flags';
import {
  cameraUnavailableReason,
  requestCameraStream,
  useBrowserCamera,
} from '@/lib/browser-camera';
import type { CameraSource, DiscoveredCamera } from '@/lib/types';

type Page<T> = { items: T[]; nextCursor: string | null };

type SourceType = 'RTSP_DIRECT' | 'HTTP_MJPEG' | 'HLS' | 'BROWSER_CAMERA';

const URL_FIELDS: Record<
  Exclude<SourceType, 'BROWSER_CAMERA'>,
  { label: string; placeholder: string }
> = {
  RTSP_DIRECT: {
    label: 'RTSP stream URL',
    placeholder: 'rtsp://admin:password@10.0.0.64:554/Streaming/Channels/101',
  },
  HTTP_MJPEG: {
    label: 'MJPEG URL',
    placeholder: 'https://camera.example.com/video.mjpg',
  },
  HLS: {
    label: 'HLS playlist URL',
    placeholder: 'https://camera.example.com/live/index.m3u8',
  },
};

export default function CamerasPage() {
  const { canManage } = useAuth();
  const [sources, setSources] = useState<CameraSource[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);

  const load = async () => {
    try {
      setSources((await api.get<Page<CameraSource>>('/sources')).items);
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
                      {source.streaming && (
                        <span className="text-xs font-medium text-green-700">
                          streaming
                        </span>
                      )}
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
                      {source.triggerCount ?? 0} trigger
                      {(source.triggerCount ?? 0) === 1 ? '' : 's'}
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
  const browserFlag = useFlag('feature.browser_camera').enabled;
  const httpFlag = useFlag('feature.http_cameras').enabled;
  const onvifFlag = useFlag('feature.onvif_discovery').enabled;
  const camera = useBrowserCamera();

  const [type, setType] = useState<SourceType>('RTSP_DIRECT');
  const [name, setName] = useState('');
  const [location, setLocation] = useState('');
  const [streamUrl, setStreamUrl] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({});

  const isDevice = type === 'BROWSER_CAMERA';
  const deviceBlocked = isDevice ? cameraUnavailableReason() : null;

  const submit = async () => {
    setBusy(true);
    setError(null);
    setFieldErrors({});
    let stream: MediaStream | null = null;
    try {
      // Permission first: a denied prompt must not leave an orphan source behind.
      if (isDevice) stream = await requestCameraStream();
      const created = await api.post<CameraSource>('/sources', {
        name,
        location: location || undefined,
        kind: type,
        streamUrl: isDevice ? undefined : streamUrl,
        timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
      });
      if (isDevice && stream) {
        const handedOver = stream;
        stream = null;
        await camera.start({ sourceId: created.id, name: created.name }, handedOver);
      }
      setName('');
      setLocation('');
      setStreamUrl('');
      onCreated();
    } catch (exception) {
      stream?.getTracks().forEach((track) => track.stop());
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
        setError(
          exception instanceof Error ? exception.message : 'Could not add the camera.',
        );
      }
    } finally {
      setBusy(false);
    }
  };

  const typeButton = (value: SourceType, label: string) => (
    <button
      key={value}
      type="button"
      onClick={() => {
        setType(value);
        setError(null);
      }}
      className={`rounded-md border px-3 py-2 text-left text-sm ${
        type === value
          ? 'border-blue-600 bg-blue-50 text-blue-900'
          : 'border-slate-300 text-slate-700 hover:bg-slate-50'
      }`}
    >
      {label}
    </button>
  );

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
          <Button
            onClick={submit}
            loading={busy}
            disabled={!name || (!isDevice && !streamUrl) || deviceBlocked !== null}
          >
            {isDevice ? 'Start streaming' : 'Add camera'}
          </Button>
        </>
      }
    >
      <div className="space-y-4">
        {error && <Alert tone="danger">{error}</Alert>}

        <div className="grid grid-cols-2 gap-2">
          {typeButton('RTSP_DIRECT', 'IP camera (RTSP)')}
          {httpFlag && typeButton('HTTP_MJPEG', 'IP camera (MJPEG)')}
          {httpFlag && typeButton('HLS', 'IP camera (HLS)')}
          {browserFlag && typeButton('BROWSER_CAMERA', "Use this device's camera")}
        </div>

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

        {isDevice ? (
          <>
            {deviceBlocked ? (
              <Alert tone="danger">{deviceBlocked}</Alert>
            ) : (
              <Alert tone="info">
                The browser will ask for camera access. Streaming continues only while
                this tab stays open, and a red banner with a Stop button stays visible.
                The screen is kept awake where the browser allows it.
              </Alert>
            )}
          </>
        ) : (
          <>
            {onvifFlag && type === 'RTSP_DIRECT' && (
              <OnvifDiscovery
                onPick={(found) => {
                  if (!name && found.name) setName(found.name);
                  if (!streamUrl) setStreamUrl(`rtsp://${found.address}:554/`);
                }}
              />
            )}
            <Field
              label={URL_FIELDS[type].label}
              required
              error={fieldErrors.streamUrl}
              hint={
                type === 'RTSP_DIRECT'
                  ? 'Credentials in the URL are encrypted at rest and never shown again.'
                  : 'Must be a public http(s) address. Credentials in the URL are not accepted.'
              }
            >
              <Input
                value={streamUrl}
                placeholder={URL_FIELDS[type].placeholder}
                onChange={(event) => setStreamUrl(event.target.value)}
              />
            </Field>

            {/* The NAT limitation is stated up front, since discovering it after a camera
                sits at PENDING forever is a far worse experience. */}
            <Alert tone="info">
              The stream must be reachable from the internet. For cameras on a private
              network, run the VisionPilot connector on site instead. It relays the feed
              out without exposing the camera.
            </Alert>
          </>
        )}
      </div>
    </Modal>
  );
}

function OnvifDiscovery({ onPick }: { onPick: (found: DiscoveredCamera) => void }) {
  const [items, setItems] = useState<DiscoveredCamera[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [scanned, setScanned] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = async (next: string | null) => {
    setBusy(true);
    setError(null);
    try {
      const query = next ? `?cursor=${encodeURIComponent(next)}` : '?refresh=true';
      const page = await api.get<Page<DiscoveredCamera>>(
        `/sources/onvif/discover${query}`,
      );
      setItems((current) => (next ? [...current, ...page.items] : page.items));
      setCursor(page.nextCursor);
      setScanned(true);
    } catch (exception) {
      setError(exception instanceof Error ? exception.message : 'Discovery failed.');
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-2 rounded-md border border-slate-200 p-3">
      <div className="flex items-center justify-between gap-3">
        <p className="text-sm text-slate-700">Find ONVIF cameras on the server network</p>
        <Button variant="secondary" loading={busy} onClick={() => void load(null)}>
          {scanned ? 'Scan again' : 'Discover'}
        </Button>
      </div>
      {error && <Alert tone="danger">{error}</Alert>}
      {scanned && items.length === 0 && !error && (
        <p className="text-xs text-slate-500">
          Nothing found. Discovery only sees cameras on the same network as the API.
        </p>
      )}
      {items.length > 0 && (
        <ul className="divide-y divide-slate-100 text-sm">
          {items.map((found) => (
            <li key={found.address} className="flex items-center justify-between py-1.5">
              <span className="min-w-0 truncate">
                {found.name ?? found.hardware ?? 'ONVIF camera'}{' '}
                <span className="text-xs text-slate-500">{found.address}</span>
              </span>
              <Button variant="ghost" onClick={() => onPick(found)}>
                Use
              </Button>
            </li>
          ))}
        </ul>
      )}
      {cursor && (
        <Button variant="ghost" loading={busy} onClick={() => void load(cursor)}>
          Load more
        </Button>
      )}
    </div>
  );
}
