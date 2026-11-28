'use client';

import { useEffect, useState } from 'react';
import Link from 'next/link';
import { api } from '@/lib/api';
import { useAuth } from '@/lib/auth-context';
import { useFlag } from '@/lib/flags';
import { formatDateTime } from '@/lib/format';
import { Alert, Button, Card, CardHeader, Field, Input, Select } from '@/components/ui';
import { InstallerWarnings } from '@/components/device-parts';
import type { Connector, Device, DeviceKind, DeviceProvision, Page } from '@/lib/types';

const KINDS: { value: DeviceKind; label: string; hint: string }[] = [
  { value: 'RELAY', label: 'VisionPilot relay', hint: 'Our ESP32 dry-contact relay.' },
  { value: 'SHELLY', label: 'Shelly (Gen2+)', hint: 'Local HTTP, public https address.' },
  { value: 'TASMOTA', label: 'Tasmota', hint: 'HTTP command interface.' },
  { value: 'HOME_ASSISTANT', label: 'Home Assistant', hint: 'REST with a long-lived token.' },
  { value: 'WEBHOOK', label: 'Generic webhook', hint: 'Templated URL and body.' },
];

type Step = 'details' | 'safety' | 'done';

const CONNECTOR_PAGE_SIZE = 50;
const CONNECTOR_MAX_PAGES = 10;

/** Active connectors of this org, following the cursor, for the "commanded via" picker. */
function ConnectorPicker({
  value,
  onChange,
}: {
  value: string;
  onChange: (id: string) => void;
}) {
  const { enabled } = useFlag('feature.connector');
  const [items, setItems] = useState<Connector[]>([]);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    if (!enabled) return;
    let cancelled = false;
    (async () => {
      const found: Connector[] = [];
      let cursor: string | null = null;
      for (let i = 0; i < CONNECTOR_MAX_PAGES; i += 1) {
        const query = new URLSearchParams({
          status: 'ACTIVE',
          limit: String(CONNECTOR_PAGE_SIZE),
        });
        if (cursor) query.set('cursor', cursor);
        const page: Page<Connector> = await api.get<Page<Connector>>(
          `/connectors?${query.toString()}`,
        );
        found.push(...page.items);
        cursor = page.nextCursor;
        if (!cursor) break;
      }
      if (!cancelled) setItems(found);
    })().catch(() => {
      if (!cancelled) setFailed(true);
    });
    return () => {
      cancelled = true;
    };
  }, [enabled]);

  if (!enabled) return null;
  return (
    <Field
      label="Commanded through"
      hint="Pick an on-site connector to reach this relay over the local network. Leave on Cloud to use the cloud broker."
    >
      <Select value={value} onChange={(e) => onChange(e.target.value)}>
        <option value="">Cloud broker</option>
        {items.map((c) => (
          <option key={c.id} value={c.id}>
            {c.name}
            {c.online ? '' : ' (offline)'}
          </option>
        ))}
      </Select>
      {failed && <p className="mt-1 text-xs text-red-600">Could not load connectors.</p>}
    </Field>
  );
}

export default function NewDevicePage() {
  const { canManage } = useAuth();
  const [step, setStep] = useState<Step>('details');
  const [kind, setKind] = useState<DeviceKind>('RELAY');
  const [name, setName] = useState('');
  const [address, setAddress] = useState('');
  const [secret, setSecret] = useState('');
  const [configText, setConfigText] = useState('{}');
  const [connectorId, setConnectorId] = useState('');
  const [failSafe, setFailSafe] = useState<'' | 'off' | 'on'>('');
  const [maxOn, setMaxOn] = useState(300);
  const [requiresConfirmation, setRequiresConfirmation] = useState(true);
  const [confirmTarget, setConfirmTarget] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [created, setCreated] = useState<Device | null>(null);
  const [provision, setProvision] = useState<DeviceProvision | null>(null);

  const thirdParty = kind !== 'RELAY';

  if (!canManage) {
    return <Alert tone="warning">Only owners and admins can add devices.</Alert>;
  }

  const detailsValid =
    name.trim().length > 0 && (!thirdParty || (address.trim().length > 0 && confirmTarget));

  const submit = async () => {
    setError(null);
    let config: Record<string, unknown> = {};
    if (thirdParty) {
      try {
        const parsed: unknown = JSON.parse(configText || '{}');
        if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
          throw new Error('not an object');
        }
        config = parsed as Record<string, unknown>;
      } catch {
        setError('Adapter settings must be a JSON object.');
        return;
      }
    }
    setBusy(true);
    try {
      const device = await api.post<Device>('/devices', {
        name: name.trim(),
        kind,
        address: thirdParty ? address.trim() : undefined,
        config,
        secret: thirdParty && secret ? secret : undefined,
        failSafeState: failSafe === '' ? undefined : failSafe === 'on',
        maxOnSeconds: maxOn,
        requiresConfirmation,
        acknowledgeConfirmationOptOut: !requiresConfirmation,
        confirmTarget: thirdParty ? confirmTarget : false,
        connectorId: kind === 'RELAY' && connectorId ? connectorId : undefined,
      });
      setCreated(device);
      if (kind === 'RELAY') {
        // The token is returned once. It lives only in this component's state.
        setProvision(await api.post<DeviceProvision>(`/devices/${device.id}/provision`));
      }
      setStep('done');
    } catch (exception) {
      setError(exception instanceof Error ? exception.message : 'Could not add the device.');
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="mx-auto max-w-2xl space-y-6">
      <div>
        <Link href="/devices" className="text-sm text-slate-500 hover:text-slate-800">
          Back to devices
        </Link>
        <h1 className="mt-1 text-xl font-semibold text-slate-900">Add a device</h1>
      </div>

      {error && <Alert tone="danger">{error}</Alert>}

      {step === 'details' && (
        <Card>
          <CardHeader title="1. What is it?" />
          <div className="space-y-4 px-5 py-4">
            <Field label="Type">
              <Select value={kind} onChange={(e) => setKind(e.target.value as DeviceKind)}>
                {KINDS.map((k) => (
                  <option key={k.value} value={k.value}>
                    {k.label}
                  </option>
                ))}
              </Select>
            </Field>
            <p className="-mt-2 text-xs text-slate-500">
              {KINDS.find((k) => k.value === kind)?.hint}
            </p>
            <Field label="Name" required>
              <Input value={name} onChange={(e) => setName(e.target.value)} maxLength={120} />
            </Field>
            {kind === 'RELAY' && (
              <ConnectorPicker value={connectorId} onChange={setConnectorId} />
            )}
            {thirdParty && (
              <>
                <Field label="Address" required hint="Public https address of the device or hub.">
                  <Input value={address} onChange={(e) => setAddress(e.target.value)} />
                </Field>
                <Field label="Token or password" hint="Stored encrypted and never shown again.">
                  <Input
                    type="password"
                    autoComplete="off"
                    value={secret}
                    onChange={(e) => setSecret(e.target.value)}
                  />
                </Field>
                <Field
                  label="Adapter settings (JSON)"
                  hint='For example {"entity_id": "switch.siren"} for Home Assistant.'
                >
                  <Input value={configText} onChange={(e) => setConfigText(e.target.value)} />
                </Field>
                <label className="flex items-start gap-2.5 text-sm text-slate-700">
                  <input
                    type="checkbox"
                    checked={confirmTarget}
                    onChange={(e) => setConfirmTarget(e.target.checked)}
                    className="mt-0.5 rounded border-slate-300 accent-blue-600"
                  />
                  I checked what this switch controls and it is safe to switch automatically.
                </label>
              </>
            )}
            <InstallerWarnings device={{ trustTier: thirdParty ? 'third_party' : 'own' }} />
            <div className="flex justify-end">
              <Button disabled={!detailsValid} onClick={() => setStep('safety')}>
                Next
              </Button>
            </div>
          </div>
        </Card>
      )}

      {step === 'safety' && (
        <Card>
          <CardHeader
            title="2. Safety"
            description="Actions cannot use a device until its fail-safe state is set."
          />
          <div className="space-y-4 px-5 py-4">
            <Field
              label="Output on power or connection loss"
              hint="For a lock, choose according to local code and what your lock does when unpowered."
            >
              <Select value={failSafe} onChange={(e) => setFailSafe(e.target.value as '' | 'off' | 'on')}>
                <option value="">Decide later (actions blocked)</option>
                <option value="off">Off</option>
                <option value="on">On</option>
              </Select>
            </Field>
            <Field label="Maximum on-time (seconds)" hint="1 to 3600. The device enforces it too.">
              <Input
                type="number"
                min={1}
                max={3600}
                value={maxOn}
                onChange={(e) => setMaxOn(Math.min(3600, Math.max(1, Number(e.target.value) || 1)))}
              />
            </Field>
            <label className="flex items-center gap-2.5 text-sm text-slate-700">
              <input
                type="checkbox"
                checked={requiresConfirmation}
                onChange={(e) => setRequiresConfirmation(e.target.checked)}
                className="rounded border-slate-300 accent-blue-600"
              />
              Require a person to confirm every action on this device (recommended for sirens, strobes and other physical outputs; turning this off is recorded in the audit log)
            </label>
            <div className="flex justify-between">
              <Button variant="secondary" onClick={() => setStep('details')}>
                Back
              </Button>
              <Button loading={busy} onClick={submit}>
                {thirdParty ? 'Register' : 'Create and get claim token'}
              </Button>
            </div>
          </div>
        </Card>
      )}

      {step === 'done' && created && (
        <Card>
          <CardHeader title="3. Done" />
          <div className="space-y-4 px-5 py-4">
            {provision ? (
              <>
                <Alert tone="warning">
                  This claim token is shown once. Copy it now. It expires{' '}
                  {formatDateTime(provision.expiresAt)}.
                </Alert>
                <code className="block break-all rounded-md bg-slate-100 px-3 py-2 text-sm select-all">
                  {provision.token}
                </code>
                <ol className="list-decimal space-y-1 pl-5 text-sm text-slate-700">
                  <li>Power the relay. It opens the Wi-Fi network VisionPilot-XXXX.</li>
                  <li>Join it with the setup code printed on the unit, then open 192.168.4.1.</li>
                  <li>Enter the setup code, your Wi-Fi details and this token.</li>
                  <li>The device turns active after its first signed heartbeat.</li>
                </ol>
                <p className="text-xs text-slate-500">
                  Bluetooth setup from the browser is planned. Until then, use the access point.
                </p>
              </>
            ) : (
              <Alert tone="success">{created.name} is registered.</Alert>
            )}
            <div className="flex justify-end">
              <Link href={`/devices/${created.id}`}>
                <Button>Open device</Button>
              </Link>
            </div>
          </div>
        </Card>
      )}
    </div>
  );
}
