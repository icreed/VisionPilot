/**
 * Server-side helpers for the session route handlers (`/api/session/*`).
 *
 * The refresh token never reaches page scripts. It lives in a `__Host-` cookie that is
 * httpOnly, Secure, SameSite=Lax, Path=/ and has no Domain, so a sibling subdomain cannot
 * overwrite it. These handlers are the only code that reads it.
 *
 * CSRF: the browser calls these handlers with cookies, so state-changing calls need more than
 * SameSite. Each request must carry an `Origin` equal to this app's origin, and logout also needs
 * an `x-csrf-token` header equal to the `__Host-vp_csrf` cookie (double submit). The CSRF value is
 * returned in the JSON body of login and refresh, so only same-origin script can read it.
 */
import { NextResponse, type NextRequest } from 'next/server';

export const REFRESH_COOKIE = '__Host-vp_rt';
export const CSRF_COOKIE = '__Host-vp_csrf';
const COOKIE_MAX_AGE_SECONDS = Number(
  process.env.SESSION_COOKIE_MAX_AGE_SECONDS ?? 60 * 60 * 24 * 30,
);

/** Where the Next server reaches the API. Falls back to the public URL for local development. */
export const API_BASE = (
  process.env.API_INTERNAL_URL ??
  process.env.NEXT_PUBLIC_API_URL ??
  'http://localhost:4000'
).replace(/\/$/, '');

function allowedOrigin(request: NextRequest): string {
  return process.env.WEB_ORIGIN ?? request.nextUrl.origin;
}

/** Reject cross-site callers. Browsers always send `Origin` on a cross-origin POST. */
export function originProblem(request: NextRequest): NextResponse | null {
  const origin = request.headers.get('origin');
  const site = request.headers.get('sec-fetch-site');
  if (origin !== allowedOrigin(request) || (site && site !== 'same-origin')) {
    return NextResponse.json({ message: 'Forbidden' }, { status: 403 });
  }
  return null;
}

export function csrfProblem(request: NextRequest): NextResponse | null {
  const header = request.headers.get('x-csrf-token');
  const cookie = request.cookies.get(CSRF_COOKIE)?.value;
  if (!header || !cookie || !timingSafeEqual(header, cookie)) {
    return NextResponse.json({ message: 'Forbidden' }, { status: 403 });
  }
  return null;
}

function timingSafeEqual(a: string, b: string): boolean {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i += 1) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

export function newCsrfToken(): string {
  const bytes = new Uint8Array(32);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
}

const COOKIE_BASE = {
  httpOnly: true,
  secure: true,
  sameSite: 'lax' as const,
  path: '/',
};

export function setSessionCookies(
  response: NextResponse,
  refreshToken: string,
  csrf: string,
): void {
  response.cookies.set(REFRESH_COOKIE, refreshToken, {
    ...COOKIE_BASE,
    maxAge: COOKIE_MAX_AGE_SECONDS,
  });
  response.cookies.set(CSRF_COOKIE, csrf, { ...COOKIE_BASE, maxAge: COOKIE_MAX_AGE_SECONDS });
}

export function clearSessionCookies(response: NextResponse): void {
  for (const name of [REFRESH_COOKIE, CSRF_COOKIE]) {
    response.cookies.set(name, '', { ...COOKIE_BASE, maxAge: 0 });
  }
}

/** Headers that let the API see the real client for throttling and audit. */
export function forwardHeaders(request: NextRequest): Record<string, string> {
  const headers: Record<string, string> = { 'Content-Type': 'application/json' };
  const forwarded = request.headers.get('x-forwarded-for');
  if (forwarded) headers['X-Forwarded-For'] = forwarded;
  const agent = request.headers.get('user-agent');
  if (agent) headers['User-Agent'] = agent;
  return headers;
}

interface TokenBody {
  accessToken: string;
  refreshToken: string;
  expiresIn: number;
  user: unknown;
}

/** Turn a successful API token response into the browser-safe body and cookies. */
export function sessionResponse(body: TokenBody): NextResponse {
  const csrf = newCsrfToken();
  const response = NextResponse.json(
    { accessToken: body.accessToken, expiresIn: body.expiresIn, user: body.user, csrfToken: csrf },
    { headers: { 'Cache-Control': 'no-store' } },
  );
  setSessionCookies(response, body.refreshToken, csrf);
  return response;
}

/** Pass an API error through, keeping the status, body and `Retry-After`. */
export async function passThroughError(upstream: Response): Promise<NextResponse> {
  const text = await upstream.text();
  const headers: Record<string, string> = {
    'Content-Type': upstream.headers.get('content-type') ?? 'application/json',
    'Cache-Control': 'no-store',
  };
  const retry = upstream.headers.get('retry-after');
  if (retry) headers['Retry-After'] = retry;
  return new NextResponse(text, { status: upstream.status, headers });
}
