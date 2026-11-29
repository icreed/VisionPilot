import { NextRequest } from 'next/server';
import { describe, expect, it } from 'vitest';
import {
  forwardHeaders,
  newCsrfToken,
  passThroughError,
  sessionResponse,
} from './session-proxy';

describe('session-proxy helpers', () => {
  it('generates distinct 64 hex char CSRF tokens', () => {
    const a = newCsrfToken();
    expect(a).toMatch(/^[0-9a-f]{64}$/);
    expect(newCsrfToken()).not.toBe(a);
  });

  it('sets hardened cookies', () => {
    const res = sessionResponse({ accessToken: 'a', refreshToken: 'r', expiresIn: 1, user: {} });
    const rt = res.cookies.get('__Host-vp_rt');
    expect(rt).toMatchObject({ httpOnly: true, secure: true, sameSite: 'lax', path: '/' });
    expect(rt?.domain).toBeUndefined();
  });

  it('forwards client address and agent only', () => {
    const request = new NextRequest('http://localhost:3000/x', {
      headers: { 'x-forwarded-for': '1.2.3.4', 'user-agent': 'ua', cookie: 'secret=1' },
    });
    expect(forwardHeaders(request)).toEqual({
      'Content-Type': 'application/json',
      'X-Forwarded-For': '1.2.3.4',
      'User-Agent': 'ua',
    });
  });

  it('passes API errors through with Retry-After', async () => {
    const res = await passThroughError(
      new Response('{"m":1}', { status: 429, headers: { 'retry-after': '7' } }),
    );
    expect(res.status).toBe(429);
    expect(res.headers.get('retry-after')).toBe('7');
    expect(await res.text()).toBe('{"m":1}');
  });
});
