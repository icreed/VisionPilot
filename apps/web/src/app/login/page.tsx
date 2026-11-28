'use client';

import { useEffect, useRef, useState } from 'react';
import Link from 'next/link';
import { useRouter } from 'next/navigation';
import { useAuth } from '@/lib/auth-context';
import { ApiError } from '@/lib/api';
import { Alert, Button, Card, Field, Input } from '@/components/ui';

const TURNSTILE_SITE_KEY = process.env.NEXT_PUBLIC_TURNSTILE_SITE_KEY ?? '';
const TURNSTILE_SRC =
  'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit';

interface TurnstileApi {
  render: (
    el: HTMLElement,
    options: { sitekey: string; callback: (token: string) => void },
  ) => string;
  remove: (id: string) => void;
  reset: (id: string) => void;
}

/** Cloudflare Turnstile widget. Loads the provider script only when a challenge is needed. */
function StepUpChallenge({
  onToken,
  resetSignal,
}: {
  onToken: (token: string) => void;
  /** Increment to reset the widget. A Turnstile token is single use, so every failed attempt needs a fresh one. */
  resetSignal: number;
}) {
  const host = useRef<HTMLDivElement>(null);
  const widget = useRef<string | null>(null);

  useEffect(() => {
    const turnstile = (window as unknown as { turnstile?: TurnstileApi })
      .turnstile;
    if (resetSignal > 0 && turnstile && widget.current) {
      turnstile.reset(widget.current);
    }
  }, [resetSignal]);

  useEffect(() => {
    let widgetId: string | null = null;
    const mount = () => {
      const turnstile = (window as unknown as { turnstile?: TurnstileApi })
        .turnstile;
      if (!turnstile || !host.current || widgetId) return;
      widgetId = turnstile.render(host.current, {
        sitekey: TURNSTILE_SITE_KEY,
        callback: onToken,
      });
      widget.current = widgetId;
    };
    const existing = document.querySelector<HTMLScriptElement>(
      `script[src="${TURNSTILE_SRC}"]`,
    );
    if (existing) {
      if ((window as unknown as { turnstile?: TurnstileApi }).turnstile) mount();
      else existing.addEventListener('load', mount);
    } else {
      const script = document.createElement('script');
      script.src = TURNSTILE_SRC;
      script.async = true;
      script.addEventListener('load', mount);
      document.head.appendChild(script);
    }
    return () => {
      const turnstile = (window as unknown as { turnstile?: TurnstileApi })
        .turnstile;
      if (turnstile && widgetId) turnstile.remove(widgetId);
      widget.current = null;
    };
  }, [onToken]);

  return <div ref={host} />;
}

export default function LoginPage() {
  const { login, user, loading } = useAuth();
  const router = useRouter();
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [stepUp, setStepUp] = useState(false);
  const [stepUpToken, setStepUpToken] = useState('');
  const [resetSignal, setResetSignal] = useState(0);
  const [needCode, setNeedCode] = useState(false);
  const [useRecovery, setUseRecovery] = useState(false);
  const [code, setCode] = useState('');

  useEffect(() => {
    if (!loading && user) router.replace('/dashboard');
  }, [user, loading, router]);

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await login({
        email,
        password,
        stepUpToken: stepUpToken || undefined,
        totpCode: needCode && !useRecovery ? code.trim() : undefined,
        recoveryCode: needCode && useRecovery ? code.trim() : undefined,
      });
    } catch (exception) {
      // The token was spent by this attempt whatever the outcome. Drop it and reset the
      // widget so the next attempt cannot resend a used token.
      setStepUpToken('');
      setResetSignal((n) => n + 1);
      if (exception instanceof ApiError && exception.code === 'step_up_required') {
        // Too many failures against this account: ask for a challenge instead of locking it.
        setStepUp(true);
        setError(
          TURNSTILE_SITE_KEY
            ? 'Complete the verification below, then sign in again.'
            : 'Extra verification is required but is not set up in this app. Contact your administrator.',
        );
        return;
      }
      if (
        exception instanceof ApiError &&
        (exception.code === 'two_factor_required' || exception.code === 'two_factor_invalid')
      ) {
        setNeedCode(true);
        setError(
          exception.code === 'two_factor_invalid'
            ? 'That code did not work. Try again.'
            : null,
        );
        return;
      }
      // Surface the API's message verbatim: it is deliberately generic ("Invalid email
      // or password") so it cannot be used to enumerate accounts.
      setError(
        exception instanceof Error ? exception.message : 'Could not sign in.',
      );
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="grid min-h-screen place-items-center px-4">
      <div className="w-full max-w-sm">
        <div className="mb-7 text-center">
          <h1 className="text-2xl font-semibold tracking-tight text-slate-900">
            VisionPilot
          </h1>
          <p className="mt-1 text-sm text-slate-500">
            AI-powered surveillance monitoring
          </p>
        </div>

        <Card className="p-6">
          <form onSubmit={submit} className="space-y-4">
            {error && <Alert tone="danger">{error}</Alert>}

            <Field label="Email">
              <Input
                type="email"
                autoComplete="email"
                required
                value={email}
                onChange={(event) => setEmail(event.target.value)}
              />
            </Field>

            <Field label="Password">
              <Input
                type="password"
                autoComplete="current-password"
                required
                value={password}
                onChange={(event) => setPassword(event.target.value)}
              />
            </Field>

            {needCode && (
              <Field
                label={useRecovery ? 'Recovery code' : 'Authenticator code'}
                hint={
                  useRecovery
                    ? 'Each recovery code works once.'
                    : 'Six digits from your authenticator app.'
                }
              >
                <Input
                  autoComplete="one-time-code"
                  inputMode={useRecovery ? 'text' : 'numeric'}
                  required
                  autoFocus
                  value={code}
                  onChange={(event) => setCode(event.target.value)}
                />
              </Field>
            )}

            {stepUp && TURNSTILE_SITE_KEY && (
              <StepUpChallenge
                onToken={setStepUpToken}
                resetSignal={resetSignal}
              />
            )}

            <Button type="submit" loading={busy} className="w-full">
              Sign in
            </Button>
            {needCode && (
              <button
                type="button"
                className="text-sm text-blue-700 hover:underline"
                onClick={() => {
                  setUseRecovery((value) => !value);
                  setCode('');
                }}
              >
                {useRecovery ? 'Use an authenticator code' : 'Use a recovery code'}
              </button>
            )}
          </form>
          <p className="mt-4 text-center text-sm">
            <Link href="/forgot-password" className="text-blue-700 hover:underline">
              Forgot your password?
            </Link>
          </p>
        </Card>
      </div>
    </div>
  );
}
