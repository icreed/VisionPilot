import { NextResponse, type NextRequest } from 'next/server';
import {
  API_BASE,
  REFRESH_COOKIE,
  clearSessionCookies,
  forwardHeaders,
  originProblem,
  sessionResponse,
} from '@/lib/session-proxy';

export const dynamic = 'force-dynamic';

/**
 * Trade the cookie for a fresh access token and rotate the cookie. Used at page load (the access
 * token is memory only) and when an access token expires.
 */
export async function POST(request: NextRequest) {
  const blocked = originProblem(request);
  if (blocked) return blocked;

  const refreshToken = request.cookies.get(REFRESH_COOKIE)?.value;
  if (!refreshToken) {
    return NextResponse.json({ message: 'No session' }, { status: 401 });
  }

  const upstream = await fetch(`${API_BASE}/api/auth/refresh`, {
    method: 'POST',
    headers: forwardHeaders(request),
    body: JSON.stringify({ refreshToken }),
    cache: 'no-store',
  });
  if (!upstream.ok) {
    // Only a definite rejection of the token ends the session. An outage or rate limit keeps the
    // cookie so the browser can retry once the API is back.
    if (upstream.status === 401 || upstream.status === 403) {
      const response = NextResponse.json(
        { message: 'Your session expired. Please sign in again.' },
        { status: 401 },
      );
      clearSessionCookies(response);
      return response;
    }
    return NextResponse.json(
      { message: 'The service is temporarily unavailable. Please try again.' },
      { status: upstream.status === 429 ? 429 : 503 },
    );
  }
  return sessionResponse(await upstream.json());
}
