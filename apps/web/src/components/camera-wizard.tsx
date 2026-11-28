'use client';

import { useEffect, useMemo, useState } from 'react';
import { ApiError, api } from '@/lib/api';
import { useFlag } from '@/lib/flags';
import { Alert, Badge, Button, Field, Input, Modal, Select, Spinner } from '@/components/ui';
import { ConsentNotice } from '@/components/consent-notice';
import { ZoneEditor } from '@/components/zone-editor';
import type {
  ActionDescriptor,
  CameraSource,
  ConnectionTestResult,
  DiscoveredCamera,
  OnvifProfile,
  Page,
  PresetDescriptor,
  Trigger,
  Zone,
} from '@/lib/types';

type Kind = 'RTSP_DIRECT' | 'HTTP_MJPEG' | 'HLS';
type Step = 'pick' | 'credentials' | 'test' | 'zones' | 'trigger' | 'review';

const STEPS: { id: Step; label: string }[] = [
  { id: 'pick', label: 'Camera' },
  { id: 'credentials', label: 'Credentials' },
  { id: 'test', label: 'Test' },
  { id: 'zones', label: 'Zones' },
  { id: 'trigger', label: 'Trigger' },
  { id: 'review', label: 'Review' },
];

const KIND_LABEL: Record<Kind, string> = {
  RTSP_DIRECT: 'IP camera (RTSP)',
  HTTP_MJPEG: 'IP camera (MJPEG)',
  HLS: 'IP camera (HLS)',
};

function message(exception: unknown, fallback: string): string {
  return exception instanceof Error ? exception.message : fallback;
}

/** Put a username and password into a URL that has none, encoding both. */
export function withCredentials(url: string, username: string, password: string): string {
  if (!username) return url;
  const at = url.indexOf('://');
  if (at < 0) return url;
  const authority = url.slice(at + 3);
  if (authority.split('/')[0].includes('@')) return url;
  const auth = encodeURIComponent(username) + (password ? `:${encodeURIComponent(password)}` : '');
  return `${url.slice(0, at + 3)}${auth}@${authority}`;
}

/**
 * Guided camera setup: pick, credentials, test, zones, preset trigger, review.
 *
 * The camera is created when the user leaves the test step, so the zone and trigger steps can
 * use real ids. A browser-camera source is not part of this flow. Credentials stay in this
 * component's state and in the request bodies; they are never written to storage or the URL.
 */
export function CameraWizard({
  open,
  onClose,
  onFinished,
  onUseDevice,
}: {
  open: boolean;
  onClose: () => void;
  onFinished: () => void;
  onUseDevice?: () => void;
}) {
  const httpFlag = useFlag('feature.http_cameras').enabled;
  const onvifFlag = useFlag('feature.onvif_discovery').enabled;
  const profilesFlag = useFlag('feature.onvif_profiles').enabled;
  const testFlag = useFlag('feature.connection_test').enabled;
  const pushFlag = useFlag('feature.push').enabled;

  const [step, setStep] = useState<Step>('pick');
  const [kind, setKind] = useState<Kind>('RTSP_DIRECT');
  const [found, setFound] = useState<DiscoveredCamera[]>([]);
  const [foundCursor, setFoundCursor] = useState<string | null>(null);
  const [scanned, setScanned] = useState(false);
  const [xaddr, setXaddr] = useState<string | null>(null);
  const [name, setName] = useState('');
  const [location, setLocation] = useState('');
  const [url, setUrl] = useState('');
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [profiles, setProfiles] = useState<OnvifProfile[]>([]);
  const [test, setTest] = useState<ConnectionTestResult | null>(null);
  const [source, setSource] = useState<CameraSource | null>(null);
  const [zones, setZones] = useState<Zone[]>([]);
  const [presets, setPresets] = useState<PresetDescriptor[]>([]);
  const [actions, setActions] = useState<ActionDescriptor[]>([]);
  const [presetId, setPresetId] = useState('');
  const [triggerName, setTriggerName] = useState('');
  const [trigger, setTrigger] = useState<Trigger | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const reset = () => {
    setStep('pick');
    setKind('RTSP_DIRECT');
    setFound([]);
    setFoundCursor(null);
    setScanned(false);
    setXaddr(null);
    setName('');
    setLocation('');
    setUrl('');
    setUsername('');
    setPassword('');
    setProfiles([]);
    setTest(null);
    setSource(null);
    setZones([]);
    setPresetId('');
    setTriggerName('');
    setTrigger(null);
    setError(null);
  };

  const close = () => {
    const done = source !== null;
    reset();
    onClose();
    if (done) onFinished();
  };

  const run = async (action: () => Promise<void>, fallback: string) => {
    setBusy(true);
    setError(null);
    try {
      await action();
    } catch (exception) {
      setError(
        exception instanceof ApiError ? exception.message : message(exception, fallback),
      );
    } finally {
      setBusy(false);
    }
  };

  useEffect(() => {
    if (step !== 'trigger' || presets.length > 0) return;
    api
      .get<{ presets: PresetDescriptor[]; actions: ActionDescriptor[] }>('/catalog')
      .then((catalog) => {
        setPresets(catalog.presets);
        setActions(catalog.actions);
      })
      .catch((exception) => setError(message(exception, 'Could not load detection types.')));
  }, [step, presets.length]);

  const preset = useMemo(() => presets.find((p) => p.id === presetId), [presets, presetId]);
  const stepIndex = STEPS.findIndex((s) => s.id === step);
  const fullUrl = withCredentials(url.trim(), username.trim(), password);

  // ---------------- actions ----------------

  const discover = (after: string | null) =>
    run(async () => {
      const query = after ? `?cursor=${encodeURIComponent(after)}` : '?refresh=true';
      const page = await api.get<Page<DiscoveredCamera>>(`/sources/onvif/discover${query}`);
      setFound((current) => (after ? [...current, ...page.items] : page.items));
      setFoundCursor(page.nextCursor);
      setScanned(true);
    }, 'Discovery failed.');

  const pick = (camera: DiscoveredCamera) => {
    setXaddr(camera.xaddrs[0] ?? null);
    if (!name && camera.name) setName(camera.name);
    if (!url) setUrl(`rtsp://${camera.address}:554/`);
    setKind('RTSP_DIRECT');
  };

  const readProfiles = () =>
    run(async () => {
      if (!xaddr) return;
      const page = await api.post<Page<OnvifProfile>>('/sources/onvif/profiles', {
        xaddr,
        username: username || undefined,
        password: password || undefined,
      });
      setProfiles(page.items);
    }, 'Could not read the camera profiles.');

  const runTest = () =>
    run(async () => {
      setTest(null);
      setTest(
        await api.post<ConnectionTestResult>('/sources/test-connection', {
          kind,
          streamUrl: url.trim(),
          username: username.trim() || undefined,
          password: password || undefined,
        }),
      );
    }, 'The test could not run.');

  const createSource = () =>
    run(async () => {
      if (source) {
        setStep('zones');
        return;
      }
      const created = await api.post<CameraSource>('/sources', {
        name: name.trim(),
        location: location.trim() || undefined,
        kind,
        streamUrl: fullUrl,
        timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
      });
      // The password is not needed again. Clear it so it does not sit in memory longer.
      setPassword('');
      setSource(created);
      setZones(created.zones ?? []);
      setStep('zones');
    }, 'Could not add the camera.');

  const addZone = async (zoneName: string, polygon: { x: number; y: number }[]) => {
    if (!source) return;
    const zone = await api.post<Zone>(`/sources/${source.id}/zones`, { name: zoneName, polygon });
    setZones((current) => [...current, zone]);
  };

  const removeZone = async (zoneId: string) => {
    if (!source) return;
    await api.delete(`/sources/${source.id}/zones/${zoneId}`);
    setZones((current) => current.filter((z) => z.id !== zoneId));
  };

  const createTrigger = () =>
    run(async () => {
      if (!source || !preset) return;
      const created = await api.post<Trigger>('/triggers', {
        sourceId: source.id,
        name: triggerName.trim() || preset.label,
        presetId: preset.id,
        config: preset.defaultConfig,
        confidenceThreshold: preset.defaultConfidenceThreshold,
        cooldownSeconds: preset.defaultCooldownSeconds,
        zoneIds: preset.zoneRequirement === 'UNUSED' ? [] : zones.map((z) => z.id),
      });
      const push = actions.find((a) => a.type === 'PUSH' && a.available);
      if (pushFlag && push) {
        await api.post(`/triggers/${created.id}/actions`, {
          type: 'PUSH',
          config: push.defaultConfig,
        });
      }
      setTrigger(created);
      setStep('review');
    }, 'Could not create the trigger.');

  // ---------------- gating ----------------

  const canContinue =
    step === 'pick'
      ? true
      : step === 'credentials'
        ? Boolean(name.trim() && url.trim())
        : true;

  const back = () => setStep(STEPS[Math.max(0, stepIndex - 1)].id);

  const footer = (
    <>
      <Button variant="secondary" onClick={close} disabled={busy}>
        {step === 'review' ? 'Close' : 'Cancel'}
      </Button>
      {stepIndex > 0 && step !== 'review' && !(source && step === 'zones') && (
        <Button variant="secondary" onClick={back} disabled={busy}>
          Back
        </Button>
      )}
      {step === 'pick' && (
        <Button onClick={() => setStep('credentials')} disabled={!canContinue}>
          Next
        </Button>
      )}
      {step === 'credentials' && (
        <Button onClick={() => setStep(testFlag ? 'test' : 'zones')} disabled={!canContinue}>
          Next
        </Button>
      )}
      {step === 'test' && (
        <Button loading={busy} onClick={createSource}>
          {test?.ok ? 'Add camera' : 'Add without a passing test'}
        </Button>
      )}
      {step === 'zones' && !source && (
        <Button loading={busy} onClick={createSource} disabled={!canContinue}>
          Add camera
        </Button>
      )}
      {step === 'zones' && source && (
        <Button onClick={() => setStep('trigger')}>{zones.length ? 'Next' : 'Skip zones'}</Button>
      )}
      {step === 'trigger' && (
        <>
          <Button variant="secondary" onClick={() => setStep('review')} disabled={busy}>
            Skip
          </Button>
          <Button loading={busy} onClick={createTrigger} disabled={!preset}>
            Create trigger
          </Button>
        </>
      )}
      {step === 'review' && <Button onClick={close}>Done</Button>}
    </>
  );

  return (
    <Modal open={open} onClose={close} title="Add a camera" footer={footer}>
      <div className="space-y-4">
        {step === 'pick' && <ConsentNotice />}
        <ol className="flex flex-wrap gap-1.5 text-xs" aria-label="Progress">
          {STEPS.map((s, index) => (
            <li
              key={s.id}
              aria-current={s.id === step ? 'step' : undefined}
              className={`rounded-full px-2.5 py-1 ${
                s.id === step
                  ? 'bg-blue-600 text-white'
                  : index < stepIndex
                    ? 'bg-blue-100 text-blue-800'
                    : 'bg-slate-100 text-slate-500'
              }`}
            >
              {index + 1}. {s.label}
            </li>
          ))}
        </ol>

        {error && <Alert tone="danger">{error}</Alert>}

        {step === 'pick' && (
          <div className="space-y-3">
            <div className="grid grid-cols-2 gap-2">
              {(['RTSP_DIRECT', ...(httpFlag ? ['HTTP_MJPEG', 'HLS'] : [])] as Kind[]).map((k) => (
                <button
                  key={k}
                  type="button"
                  onClick={() => setKind(k)}
                  className={`rounded-md border px-3 py-2 text-left text-sm ${
                    kind === k
                      ? 'border-blue-600 bg-blue-50 text-blue-900'
                      : 'border-slate-300 text-slate-700 hover:bg-slate-50'
                  }`}
                >
                  {KIND_LABEL[k]}
                </button>
              ))}
            </div>
            {onUseDevice && (
              <Button variant="ghost" onClick={onUseDevice}>
                Use this device&apos;s camera instead
              </Button>
            )}
            {onvifFlag && kind === 'RTSP_DIRECT' && (
              <div className="space-y-2 rounded-md border border-slate-200 p-3">
                <div className="flex items-center justify-between gap-3">
                  <p className="text-sm text-slate-700">Find ONVIF cameras on the server network</p>
                  <Button variant="secondary" loading={busy} onClick={() => void discover(null)}>
                    {scanned ? 'Scan again' : 'Discover'}
                  </Button>
                </div>
                {scanned && found.length === 0 && (
                  <p className="text-xs text-slate-500">
                    Nothing found. Discovery only sees cameras on the same network as the API.
                  </p>
                )}
                <ul className="divide-y divide-slate-100 text-sm">
                  {found.map((camera) => (
                    <li key={camera.address} className="flex items-center justify-between py-1.5">
                      <span className="min-w-0 truncate">
                        {camera.name ?? camera.hardware ?? 'ONVIF camera'}{' '}
                        <span className="text-xs text-slate-500">{camera.address}</span>
                      </span>
                      <Button
                        variant={xaddr === camera.xaddrs[0] ? 'primary' : 'ghost'}
                        onClick={() => pick(camera)}
                      >
                        {xaddr === camera.xaddrs[0] ? 'Chosen' : 'Use'}
                      </Button>
                    </li>
                  ))}
                </ul>
                {foundCursor && (
                  <Button variant="ghost" loading={busy} onClick={() => void discover(foundCursor)}>
                    Load more
                  </Button>
                )}
              </div>
            )}
            <p className="text-xs text-slate-500">
              Or skip discovery and type the address on the next step.
            </p>
          </div>
        )}

        {step === 'credentials' && (
          <div className="space-y-3">
            <Field label="Name" required>
              <Input
                value={name}
                placeholder="Front gate"
                onChange={(event) => setName(event.target.value)}
              />
            </Field>
            <Field label="Location">
              <Input value={location} onChange={(event) => setLocation(event.target.value)} />
            </Field>
            <Field
              label="Stream address"
              required
              hint="Do not put the password in the address. Use the fields below."
            >
              <Input
                value={url}
                placeholder={
                  kind === 'RTSP_DIRECT'
                    ? 'rtsp://10.0.0.64:554/Streaming/Channels/101'
                    : 'https://camera.example.com/video'
                }
                onChange={(event) => setUrl(event.target.value)}
              />
            </Field>
            {kind === 'RTSP_DIRECT' && (
              <div className="grid gap-3 sm:grid-cols-2">
                <Field label="Username">
                  <Input
                    autoComplete="off"
                    value={username}
                    onChange={(event) => setUsername(event.target.value)}
                  />
                </Field>
                <Field label="Password" hint="Encrypted at rest and never shown again.">
                  <Input
                    type="password"
                    autoComplete="new-password"
                    value={password}
                    onChange={(event) => setPassword(event.target.value)}
                  />
                </Field>
              </div>
            )}
            {profilesFlag && xaddr && (
              <div className="space-y-2 rounded-md border border-slate-200 p-3">
                <div className="flex items-center justify-between gap-3">
                  <p className="text-sm text-slate-700">Read stream profiles from the camera</p>
                  <Button variant="secondary" loading={busy} onClick={readProfiles}>
                    Read profiles
                  </Button>
                </div>
                {profiles.length > 0 && (
                  <ul className="divide-y divide-slate-100 text-sm">
                    {profiles.map((profile) => (
                      <li key={profile.token} className="flex items-center justify-between py-1.5">
                        <span className="min-w-0 truncate">
                          {profile.name}{' '}
                          <span className="text-xs text-slate-500">
                            {[profile.codec, profile.width && `${profile.width}x${profile.height}`]
                              .filter(Boolean)
                              .join(' ')}
                          </span>
                        </span>
                        {profile.streamUri && (
                          <Button variant="ghost" onClick={() => setUrl(profile.streamUri ?? '')}>
                            Use
                          </Button>
                        )}
                      </li>
                    ))}
                  </ul>
                )}
                <p className="text-xs text-slate-500">
                  Profiles are read from the server, so this only works for cameras with a public
                  address. For a camera on your own network, type its address above.
                </p>
              </div>
            )}
            <Alert tone="info">
              The stream must be reachable from the internet. For cameras on a private network,
              run the VisionPilot connector on site instead.
            </Alert>
          </div>
        )}

        {step === 'test' && (
          <div className="space-y-3">
            <p className="text-sm text-slate-700">
              The server connects once, grabs a frame and reports what it saw. Nothing is saved
              yet.
            </p>
            <Button loading={busy} onClick={runTest}>
              {test ? 'Test again' : 'Run test'}
            </Button>
            {busy && !test && <Spinner className="size-5 text-slate-400" />}
            {test && !test.ok && <Alert tone="danger">{test.error ?? 'The test failed.'}</Alert>}
            {test?.ok && (
              <div className="space-y-2">
                <div className="flex flex-wrap gap-2 text-xs">
                  <Badge tone="success">connected</Badge>
                  {test.codec && <Badge>{test.codec}</Badge>}
                  {test.width && <Badge>{`${test.width}x${test.height}`}</Badge>}
                  {test.latencyMs !== null && <Badge>{`${test.latencyMs} ms`}</Badge>}
                </div>
                {test.snapshotBase64 && (
                  // eslint-disable-next-line @next/next/no-img-element
                  <img
                    alt="Frame from the camera"
                    className="max-h-56 rounded-md border border-slate-200"
                    src={`data:image/jpeg;base64,${test.snapshotBase64}`}
                  />
                )}
              </div>
            )}
          </div>
        )}

        {step === 'zones' && !source && (
          <p className="text-sm text-slate-700">
            The camera is added first so zones can be drawn on it.
          </p>
        )}
        {step === 'zones' && source && (
          <div className="space-y-2">
            <p className="text-sm text-slate-700">
              Draw areas the detections should care about. This is optional.
            </p>
            <ZoneEditor
              zones={zones}
              backgroundUrl={
                test?.snapshotBase64 ? `data:image/jpeg;base64,${test.snapshotBase64}` : null
              }
              onCreate={addZone}
              onDelete={removeZone}
            />
          </div>
        )}

        {step === 'trigger' && (
          <div className="space-y-3">
            {presets.length === 0 ? (
              <Spinner className="size-5 text-slate-400" />
            ) : (
              <>
                <Field label="What should it look for?">
                  <Select
                    value={presetId}
                    onChange={(event) => {
                      setPresetId(event.target.value);
                      const chosen = presets.find((p) => p.id === event.target.value);
                      if (chosen && !triggerName) setTriggerName(chosen.label);
                    }}
                  >
                    <option value="">Choose</option>
                    {presets.map((p) => (
                      <option key={p.id} value={p.id}>
                        {p.label}
                      </option>
                    ))}
                  </Select>
                </Field>
                {preset && <p className="text-xs text-slate-500">{preset.description}</p>}
                {preset?.zoneRequirement === 'REQUIRED' && zones.length === 0 && (
                  <Alert tone="warning">
                    This detection needs a zone. Go back and draw one, or choose another.
                  </Alert>
                )}
                <Field label="Trigger name">
                  <Input
                    value={triggerName}
                    onChange={(event) => setTriggerName(event.target.value)}
                  />
                </Field>
                {pushFlag && (
                  <p className="text-xs text-slate-500">
                    A push notification to your team is added. Change actions on the trigger page.
                  </p>
                )}
              </>
            )}
          </div>
        )}

        {step === 'review' && source && (
          <dl className="grid grid-cols-[8rem_1fr] gap-y-2 text-sm">
            <dt className="text-slate-500">Camera</dt>
            <dd>{source.name}</dd>
            <dt className="text-slate-500">Address</dt>
            <dd className="truncate">{source.redactedUrl}</dd>
            <dt className="text-slate-500">Test</dt>
            <dd>
              {test?.ok
                ? `Passed${test.codec ? `, ${test.codec}` : ''}${test.width ? ` ${test.width}x${test.height}` : ''}`
                : testFlag
                  ? 'Not passed'
                  : 'Not run'}
            </dd>
            <dt className="text-slate-500">Zones</dt>
            <dd>{zones.length ? zones.map((z) => z.name).join(', ') : 'None'}</dd>
            <dt className="text-slate-500">Trigger</dt>
            <dd>{trigger ? trigger.name : 'None yet'}</dd>
          </dl>
        )}
      </div>
    </Modal>
  );
}
