'use client';

import { useCallback, useEffect, useState } from 'react';
import { api } from '@/lib/api';
import { useAuth } from '@/lib/auth-context';
import { FlagGate } from '@/components/flag-gate';
import { PreferencesCard } from '@/components/notification-prefs';
import { OnCallCard } from '@/components/oncall';
import { useFlag } from '@/lib/flags';
import { formatRelative } from '@/lib/format';
import {
  currentSubscription,
  disablePush,
  enablePush,
  pushSupported,
  storedSubscriptionId,
} from '@/lib/push';
import {
  Alert,
  Badge,
  Button,
  Card,
  CardHeader,
  EmptyState,
  Field,
  Input,
  Spinner,
} from '@/components/ui';
import type { Page, PushSubscriptionRecord, VoiceConsent } from '@/lib/types';

const PAGE_SIZE = 25;

function message(exception: unknown, fallback: string): string {
  return exception instanceof Error ? exception.message : fallback;
}

export default function NotificationSettingsPage() {
  const { canManage } = useAuth();
  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-xl font-semibold text-slate-900">Notifications</h1>
        <p className="mt-1 text-sm text-slate-500">
          Where alerts reach you, when they stay quiet, and who is on call.
        </p>
      </div>
      <PreferencesGate />
      <FlagGate flag="feature.oncall">
        <OnCallCard />
      </FlagGate>
      <FlagGate flag="feature.push">
        <PushCard />
      </FlagGate>
      {canManage && (
        <FlagGate flag="feature.voice">
          <VoiceConsentCard />
        </FlagGate>
      )}
    </div>
  );
}

function PreferencesGate() {
  const prefs = useFlag('feature.channel_prefs');
  const quiet = useFlag('feature.quiet_hours');
  if (prefs.loading || quiet.loading) return null;
  return prefs.enabled || quiet.enabled ? <PreferencesCard /> : null;
}

// ---------------- Push ----------------

function PushCard() {
  const [items, setItems] = useState<PushSubscriptionRecord[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [subscribed, setSubscribed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const supported = pushSupported();

  const load = useCallback(async (after: string | null) => {
    const query = new URLSearchParams({ limit: String(PAGE_SIZE) });
    if (after) query.set('cursor', after);
    const page = await api.get<Page<PushSubscriptionRecord>>(
      `/push/subscriptions?${query.toString()}`,
    );
    setItems((current) => (after ? [...current, ...page.items] : page.items));
    setCursor(page.nextCursor);
  }, []);

  useEffect(() => {
    void (async () => {
      try {
        await load(null);
        setSubscribed(Boolean(await currentSubscription()) && Boolean(await storedSubscriptionId()));
      } catch (exception) {
        setError(message(exception, 'Could not load push subscriptions.'));
      }
    })();
  }, [load]);

  const run = async (action: () => Promise<void>) => {
    setBusy(true);
    setError(null);
    try {
      await action();
      await load(null);
      setSubscribed(Boolean(await currentSubscription()) && Boolean(await storedSubscriptionId()));
    } catch (exception) {
      setError(message(exception, 'That did not work.'));
    } finally {
      setBusy(false);
    }
  };

  const remove = (id: string) =>
    run(async () => {
      await api.delete(`/push/subscriptions/${id}`);
    });

  return (
    <Card>
      <CardHeader
        title="Push notifications"
        description="Alerts on this device from the installed app or browser."
        action={
          supported ? (
            subscribed ? (
              <div className="flex gap-2">
                <Button
                  variant="secondary"
                  loading={busy}
                  onClick={() => run(() => api.post('/push/test').then(() => undefined))}
                >
                  Send test
                </Button>
                <Button variant="secondary" loading={busy} onClick={() => run(disablePush)}>
                  Turn off here
                </Button>
              </div>
            ) : (
              <Button loading={busy} onClick={() => run(enablePush)}>
                Turn on here
              </Button>
            )
          ) : undefined
        }
      />
      <div className="space-y-4 px-5 py-4">
        {!supported && (
          <Alert tone="warning">
            This browser does not support web push. On iPhone, add the app to the home screen
            first.
          </Alert>
        )}
        {error && <Alert tone="danger">{error}</Alert>}
        {items.length === 0 ? (
          <EmptyState
            title="No devices subscribed"
            description="Turn notifications on from each phone or browser that should get alerts."
          />
        ) : (
          <ul className="divide-y divide-slate-100">
            {items.map((item) => (
              <li key={item.id} className="flex items-center justify-between gap-3 py-2.5">
                <div className="min-w-0">
                  <p className="truncate text-sm text-slate-800">
                    {item.userAgent ?? 'Unknown device'}
                  </p>
                  <p className="text-xs text-slate-500">
                    {item.service} · added {formatRelative(item.createdAt)}
                    {item.lastSuccessAt && ` · last delivered ${formatRelative(item.lastSuccessAt)}`}
                  </p>
                </div>
                <Button variant="ghost" disabled={busy} onClick={() => remove(item.id)}>
                  Remove
                </Button>
              </li>
            ))}
          </ul>
        )}
        {cursor && (
          <Button variant="secondary" onClick={() => void load(cursor)}>
            Load more
          </Button>
        )}
      </div>
    </Card>
  );
}

// ---------------- Voice consent ----------------

function VoiceConsentCard() {
  const [items, setItems] = useState<VoiceConsent[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [phone, setPhone] = useState('');
  const [holder, setHolder] = useState('');
  const [evidence, setEvidence] = useState('');
  const [confirmed, setConfirmed] = useState(false);

  const load = useCallback(async (after: string | null) => {
    const query = new URLSearchParams({ limit: String(PAGE_SIZE) });
    if (after) query.set('cursor', after);
    const page = await api.get<Page<VoiceConsent>>(`/voice/consents?${query.toString()}`);
    setItems((current) => (after ? [...current, ...page.items] : page.items));
    setCursor(page.nextCursor);
  }, []);

  useEffect(() => {
    load(null)
      .catch((exception) => setError(message(exception, 'Could not load consents.')))
      .finally(() => setLoading(false));
  }, [load]);

  const grant = async () => {
    setBusy(true);
    setError(null);
    try {
      await api.post('/voice/consents', {
        phone: phone.trim(),
        holderName: holder.trim(),
        evidence: evidence.trim(),
        confirmConsentObtained: confirmed,
      });
      setPhone('');
      setHolder('');
      setEvidence('');
      setConfirmed(false);
      await load(null);
    } catch (exception) {
      setError(message(exception, 'Could not record consent.'));
    } finally {
      setBusy(false);
    }
  };

  const revoke = async (id: string) => {
    setBusy(true);
    setError(null);
    try {
      await api.delete(`/voice/consents/${id}`);
      await load(null);
    } catch (exception) {
      setError(message(exception, 'Could not revoke consent.'));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Card>
      <CardHeader
        title="Voice call consent"
        description="A number is only called while it has active consent. Revoking takes effect at once."
      />
      <div className="space-y-5 px-5 py-4">
        {error && <Alert tone="danger">{error}</Alert>}
        <div className="grid gap-3 sm:grid-cols-3">
          <Field label="Phone number" hint="International format, e.g. +2348012345678">
            <Input value={phone} onChange={(event) => setPhone(event.target.value)} />
          </Field>
          <Field label="Person">
            <Input value={holder} onChange={(event) => setHolder(event.target.value)} />
          </Field>
          <Field label="How consent was given">
            <Input value={evidence} onChange={(event) => setEvidence(event.target.value)} />
          </Field>
        </div>
        <label className="flex items-center gap-2.5 text-sm text-slate-700">
          <input
            type="checkbox"
            checked={confirmed}
            onChange={(event) => setConfirmed(event.target.checked)}
          />
          I confirm this person agreed to receive automated alert calls.
        </label>
        <Button
          loading={busy}
          disabled={!confirmed || !phone || !holder || evidence.length < 3}
          onClick={grant}
        >
          Record consent
        </Button>

        {loading ? (
          <Spinner className="size-6 text-slate-400" />
        ) : items.length === 0 ? (
          <EmptyState
            title="No consent records"
            description="Voice actions will refuse every number until one is recorded."
          />
        ) : (
          <ul className="divide-y divide-slate-100">
            {items.map((item) => (
              <li key={item.id} className="flex items-center justify-between gap-3 py-2.5">
                <div className="min-w-0">
                  <p className="text-sm text-slate-800">
                    {item.phone} · {item.holderName}{' '}
                    <Badge tone={item.revokedAt ? 'neutral' : 'success'}>
                      {item.revokedAt ? 'revoked' : 'active'}
                    </Badge>
                  </p>
                  <p className="truncate text-xs text-slate-500">{item.evidence}</p>
                </div>
                {!item.revokedAt && (
                  <Button variant="ghost" disabled={busy} onClick={() => revoke(item.id)}>
                    Revoke
                  </Button>
                )}
              </li>
            ))}
          </ul>
        )}
        {cursor && (
          <Button variant="secondary" onClick={() => void load(cursor)}>
            Load more
          </Button>
        )}
      </div>
    </Card>
  );
}
