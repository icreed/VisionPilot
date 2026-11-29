'use client';

import { useState } from 'react';
import { api } from '@/lib/api';
import { useAuth } from '@/lib/auth-context';
import { FlagGate } from '@/components/flag-gate';
import { Alert, Badge, Button, Card, CardHeader, Field, Input } from '@/components/ui';

function message(exception: unknown, fallback: string): string {
  return exception instanceof Error ? exception.message : fallback;
}

export default function SecuritySettingsPage() {
  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-xl font-semibold text-slate-900">Security</h1>
        <p className="mt-1 text-sm text-slate-500">Email verification and two-factor sign-in.</p>
      </div>
      <FlagGate flag="feature.email_verification">
        <VerificationCard />
      </FlagGate>
      <FlagGate flag="feature.two_factor">
        <TwoFactorCard />
      </FlagGate>
    </div>
  );
}

function VerificationCard() {
  const { user } = useAuth();
  const [busy, setBusy] = useState(false);
  const [sent, setSent] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const send = async () => {
    setBusy(true);
    setError(null);
    try {
      await api.post('/auth/email-verification/send');
      setSent(true);
    } catch (exception) {
      setError(message(exception, 'Could not send the email.'));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Card>
      <CardHeader title="Email address" />
      <div className="space-y-3 p-4">
        {error && <Alert tone="danger">{error}</Alert>}
        <p className="text-sm text-slate-700">
          {user?.email}{' '}
          {user?.emailVerified ? (
            <Badge tone="success">Verified</Badge>
          ) : (
            <Badge tone="warning">Not verified</Badge>
          )}
        </p>
        {!user?.emailVerified && (
          <>
            <p className="text-sm text-slate-500">
              Until you verify, you cannot add actions that send email, SMS, voice or push alerts.
            </p>
            {sent ? (
              <Alert tone="success">Check your inbox for the verification link.</Alert>
            ) : (
              <Button onClick={send} loading={busy}>
                Send verification email
              </Button>
            )}
          </>
        )}
      </div>
    </Card>
  );
}

function TwoFactorCard() {
  const { user, refreshUser } = useAuth();
  const [secret, setSecret] = useState<{ secret: string; otpauthUri: string } | null>(null);
  const [code, setCode] = useState('');
  const [recovery, setRecovery] = useState<string[] | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const run = async (action: () => Promise<void>) => {
    setBusy(true);
    setError(null);
    try {
      await action();
    } catch (exception) {
      setError(message(exception, 'That did not work.'));
    } finally {
      setBusy(false);
    }
  };

  const start = () =>
    run(async () => {
      setSecret(await api.post('/auth/2fa/enrol'));
    });

  const confirm = (event: React.FormEvent) => {
    event.preventDefault();
    return run(async () => {
      const result = await api.post<{ recoveryCodes: string[] }>('/auth/2fa/confirm', { code });
      setRecovery(result.recoveryCodes);
      setSecret(null);
      setCode('');
      await refreshUser();
    });
  };

  return (
    <Card>
      <CardHeader title="Two-factor authentication" />
      <div className="space-y-4 p-4">
        {error && <Alert tone="danger">{error}</Alert>}
        {user?.twoFactorRequired && (
          <Alert tone="warning">
            Your role requires two-factor authentication. Set it up to continue using VisionPilot.
          </Alert>
        )}

        {recovery && (
          <div className="space-y-2">
            <Alert tone="warning">
              Save these recovery codes now. Each works once and they are not shown again.
            </Alert>
            <pre className="rounded-md bg-slate-50 p-3 text-sm text-slate-800">
              {recovery.join('\n')}
            </pre>
            <Button variant="secondary" onClick={() => setRecovery(null)}>
              I saved them
            </Button>
          </div>
        )}

        {!recovery && user?.twoFactorEnabled && (
          <p className="text-sm text-slate-700">
            <Badge tone="success">On</Badge> You are asked for a code each time you sign in.
          </p>
        )}

        {!recovery && !user?.twoFactorEnabled && !secret && (
          <Button onClick={start} loading={busy}>
            Set up two-factor
          </Button>
        )}

        {secret && (
          <form onSubmit={confirm} className="space-y-3">
            <p className="text-sm text-slate-700">
              Add this key to your authenticator app (time based, six digits), then enter the code
              it shows.
            </p>
            <code className="block break-all rounded-md bg-slate-50 p-3 text-sm">
              {secret.secret}
            </code>
            <details className="text-xs text-slate-500">
              <summary>Setup link</summary>
              <code className="break-all">{secret.otpauthUri}</code>
            </details>
            <Field label="Code from the app">
              <Input
                inputMode="numeric"
                autoComplete="one-time-code"
                required
                value={code}
                onChange={(event) => setCode(event.target.value)}
              />
            </Field>
            <Button type="submit" loading={busy}>
              Confirm and turn on
            </Button>
          </form>
        )}
      </div>
    </Card>
  );
}
