'use client';

import { useEffect, useRef, useState } from 'react';
import Link from 'next/link';
import { api } from '@/lib/api';
import { useHashToken } from '@/lib/use-hash-token';
import { Alert, Card, Spinner } from '@/components/ui';

export default function VerifyEmailPage() {
  const { token, ready } = useHashToken();
  const [state, setState] = useState<'working' | 'ok' | 'failed'>('working');
  const started = useRef(false);

  useEffect(() => {
    if (!ready || started.current) return;
    started.current = true;
    if (!token) {
      setState('failed');
      return;
    }
    api
      .anonymousPost('/auth/email-verification/confirm', { token })
      .then(() => setState('ok'))
      .catch(() => setState('failed'));
  }, [ready, token]);

  return (
    <div className="grid min-h-screen place-items-center px-4">
      <div className="w-full max-w-sm">
        <h1 className="mb-6 text-center text-2xl font-semibold text-slate-900">Verify email</h1>
        <Card className="p-6">
          {state === 'working' && <Spinner className="mx-auto size-6 text-slate-400" />}
          {state === 'ok' && (
            <Alert tone="success">
              Email verified.{' '}
              <Link href="/login" className="underline">
                Continue
              </Link>
            </Alert>
          )}
          {state === 'failed' && (
            <Alert tone="danger">
              This link is invalid or has expired. Request a new one from Settings, Security.
            </Alert>
          )}
        </Card>
      </div>
    </div>
  );
}
