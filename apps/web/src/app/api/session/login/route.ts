import type { NextRequest } from 'next/server';
import {
  API_BASE,
  forwardHeaders,
  originProblem,
  passThroughError,
  sessionResponse,
} from '@/lib/session-proxy';

export const dynamic = 'force-dynamic';

/** Sign in. The refresh token goes into a `__Host-` cookie; the body carries the access token. */
export async function POST(request: NextRequest) {
  const blocked = originProblem(request);
  if (blocked) return blocked;

  const upstream = await fetch(`${API_BASE}/api/auth/login`, {
    method: 'POST',
    headers: forwardHeaders(request),
    body: await request.text(),
    cache: 'no-store',
  });
  if (!upstream.ok) return passThroughError(upstream);
  return sessionResponse(await upstream.json());
}
