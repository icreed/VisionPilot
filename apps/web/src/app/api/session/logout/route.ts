import { NextResponse, type NextRequest } from 'next/server';
import {
  API_BASE,
  REFRESH_COOKIE,
  clearSessionCookies,
  csrfProblem,
  forwardHeaders,
  originProblem,
} from '@/lib/session-proxy';

export const dynamic = 'force-dynamic';

/** Revoke the refresh token server-side and clear both cookies. Needs Origin and CSRF. */
export async function POST(request: NextRequest) {
  const blocked = originProblem(request) ?? csrfProblem(request);
  if (blocked) return blocked;

  const refreshToken = request.cookies.get(REFRESH_COOKIE)?.value;
  if (refreshToken) {
    try {
      await fetch(`${API_BASE}/api/auth/logout`, {
        method: 'POST',
        headers: forwardHeaders(request),
        body: JSON.stringify({ refreshToken }),
        cache: 'no-store',
      });
    } catch {
      // The cookie is cleared regardless; a failed revoke must not keep the user signed in.
    }
  }
  const response = NextResponse.json({ ok: true }, { headers: { 'Cache-Control': 'no-store' } });
  clearSessionCookies(response);
  return response;
}
