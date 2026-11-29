'use client';

import { useState } from 'react';
import Link from 'next/link';
import { api } from '@/lib/api';
import { useHashToken } from '@/lib/use-hash-token';
import { Alert, Button, Card, Field, Input } from '@/components/ui';

export default function ResetPasswordPage() {
  const { token, ready } = useHashToken();
  const [password, setPassword] = useState('');
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await api.anonymousPost('/auth/password-reset/confirm', { token, password });
      setDone(true);
    } catch (exception) {
      setError(exception instanceof Error ? exception.message : 'Could not reset the password.');
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="grid min-h-screen place-items-center px-4">
      <div className="w-full max-w-sm">
        <h1 className="mb-6 text-center text-2xl font-semibold text-slate-900">Choose a new password</h1>
        <Card className="p-6">
          {done ? (
            <Alert tone="success">
              Password changed. All other sessions were signed out.{' '}
              <Link href="/login" className="underline">
                Sign in
              </Link>
            </Alert>
          ) : ready && !token ? (
            <Alert tone="danger">
              This link is incomplete. Request a new one from the sign-in page.
            </Alert>
          ) : (
            <form onSubmit={submit} className="space-y-4">
              {error && <Alert tone="danger">{error}</Alert>}
              <Field label="New password" hint="At least 12 characters.">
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
                Change password
              </Button>
            </form>
          )}
        </Card>
      </div>
    </div>
  );
}
