import { NextRequest } from 'next/server';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { CSRF_COOKIE, REFRESH_COOKIE } from '@/lib/session-proxy';
import { POST as logout } from './logout/route';
import { POST as refresh } from './refresh/route';

const ORIGIN = 'http://localhost:3000';

function req(path: string, opts: { cookies?: Record<string, string>; headers?: Record<string, string> } = {}) {
  const headers: Record<string, string> = { origin: ORIGIN, ...opts.headers };
  if (opts.cookies) {
    headers.cookie = Object.entries(opts.cookies)
      .map(([k, v]) => `${k}=${v}`)
      .join('; ');
  }
  return new NextRequest(`${ORIGIN}${path}`, { method: 'POST', headers });
}

const fetchMock = vi.fn();

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal('fetch', fetchMock);
});
afterEach(() => vi.unstubAllGlobals());

describe('POST /api/session/refresh', () => {
  it('rejects a foreign origin without calling the API', async () => {
    const res = await refresh(
      req('/api/session/refresh', { cookies: { [REFRESH_COOKIE]: 'rt' }, headers: { origin: 'https://evil.example' } }),
    );
    expect(res.status).toBe(403);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('rejects a cross-site fetch metadata header', async () => {
    const res = await refresh(
      req('/api/session/refresh', { cookies: { [REFRESH_COOKIE]: 'rt' }, headers: { 'sec-fetch-site': 'cross-site' } }),
    );
    expect(res.status).toBe(403);
  });

  it('returns 401 when there is no cookie', async () => {
    const res = await refresh(req('/api/session/refresh'));
    expect(res.status).toBe(401);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('rotates the cookie and keeps the refresh token out of the body', async () => {
    fetchMock.mockResolvedValue(
      new Response(
        JSON.stringify({ accessToken: 'at', refreshToken: 'rt2', expiresIn: 900, user: { id: 'u1' } }),
        { status: 200 },
      ),
    );
    const res = await refresh(req('/api/session/refresh', { cookies: { [REFRESH_COOKIE]: 'rt1' } }));
    expect(res.status).toBe(200);
    const body = await res.json();
    expect(body.accessToken).toBe('at');
    expect(body.refreshToken).toBeUndefined();
    expect(body.csrfToken).toMatch(/^[0-9a-f]{64}$/);
    expect(res.cookies.get(REFRESH_COOKIE)?.value).toBe('rt2');
    expect(res.cookies.get(CSRF_COOKIE)?.value).toBe(body.csrfToken);
    expect(res.headers.get('cache-control')).toBe('no-store');
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toMatch(/\/api\/auth\/refresh$/);
    expect(JSON.parse(init.body)).toEqual({ refreshToken: 'rt1' });
  });

  it.each([401, 403])('clears cookies when the API answers %i', async (status) => {
    fetchMock.mockResolvedValue(new Response('{}', { status }));
    const res = await refresh(req('/api/session/refresh', { cookies: { [REFRESH_COOKIE]: 'rt' } }));
    expect(res.status).toBe(401);
    expect(res.cookies.get(REFRESH_COOKIE)?.value).toBe('');
    expect(res.cookies.get(CSRF_COOKIE)?.value).toBe('');
  });

  it.each([
    [429, 429],
    [500, 503],
    [502, 503],
  ])('keeps the cookie when the API answers %i', async (upstream, expected) => {
    fetchMock.mockResolvedValue(new Response('{}', { status: upstream }));
    const res = await refresh(req('/api/session/refresh', { cookies: { [REFRESH_COOKIE]: 'rt' } }));
    expect(res.status).toBe(expected);
    expect(res.cookies.get(REFRESH_COOKIE)).toBeUndefined();
  });
});

describe('POST /api/session/logout', () => {
  it('requires a matching CSRF header and cookie', async () => {
    const missing = await logout(req('/api/session/logout', { cookies: { [REFRESH_COOKIE]: 'rt' } }));
    expect(missing.status).toBe(403);
    const mismatch = await logout(
      req('/api/session/logout', {
        cookies: { [REFRESH_COOKIE]: 'rt', [CSRF_COOKIE]: 'aaaa' },
        headers: { 'x-csrf-token': 'bbbb' },
      }),
    );
    expect(mismatch.status).toBe(403);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('revokes upstream and clears cookies', async () => {
    fetchMock.mockResolvedValue(new Response('{}', { status: 200 }));
    const res = await logout(
      req('/api/session/logout', {
        cookies: { [REFRESH_COOKIE]: 'rt', [CSRF_COOKIE]: 'tok' },
        headers: { 'x-csrf-token': 'tok' },
      }),
    );
    expect(res.status).toBe(200);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(res.cookies.get(REFRESH_COOKIE)?.value).toBe('');
  });

  it('clears cookies even when the upstream revoke fails', async () => {
    fetchMock.mockRejectedValue(new Error('down'));
    const res = await logout(
      req('/api/session/logout', {
        cookies: { [REFRESH_COOKIE]: 'rt', [CSRF_COOKIE]: 'tok' },
        headers: { 'x-csrf-token': 'tok' },
      }),
    );
    expect(res.status).toBe(200);
    expect(res.cookies.get(CSRF_COOKIE)?.value).toBe('');
  });
});
