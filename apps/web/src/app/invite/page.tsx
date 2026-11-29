'use client';

import { useState } from 'react';
import Link from 'next/link';
import { api } from '@/lib/api';
import { useHashToken } from '@/lib/use-hash-token';
import { Alert, Button, Card, Field, Input } from '@/components/ui';

export default function AcceptInvitePage() {
  const { token, ready } = useHashToken();
  const [name, setName] = useState('');
  const [password, setPassword] = useState('');
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await api.anonymousPost('/auth/invites/accept', {
        token,
        password,
        name: name.trim() || undefined,
      });
      setDone(true);
    } catch (exception) {
      setError(exception instanceof Error ? exception.message : 'Could not accept the invite.');
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="grid min-h-screen place-items-center px-4">
      <div className="w-full max-w-sm">
        <h1 className="mb-6 text-center text-2xl font-semibold text-slate-900">Join VisionPilot</h1>
        <Card className="p-6">
          {done ? (
            <Alert tone="success">
              Your account is ready.{' '}
              <Link href="/login" className="underline">
                Sign in
              </Link>
            </Alert>
          ) : ready && !token ? (
            <Alert tone="danger">This invite link is incomplete. Ask for a new invite.</Alert>
          ) : (
            <form onSubmit={submit} className="space-y-4">
              {error && <Alert tone="danger">{error}</Alert>}
              <Field label="Your name">
                <Input
                  autoComplete="name"
                  value={name}
                  onChange={(event) => setName(event.target.value)}
                />
              </Field>
              <Field label="Password" hint="At least 12 characters.">
                <Input
                  type="password"
                  autoComplete="new-password"
                  minLength={12}
                  required
                  value={password}
                  onChange={(event) => setPassword(event.target.value)}
                />
              </Field>
              <Button type="submit" loading={busy} className="w-full">
                Create account
              </Button>
            </form>
          )}
        </Card>
      </div>
    </div>
  );
}
