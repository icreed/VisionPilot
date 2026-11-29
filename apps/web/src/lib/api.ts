/**
 * API client.
 *
 * Session model (docs/SECURITY.md, Cookie sessions):
 *
 * - The refresh token lives only in an httpOnly `__Host-` cookie, set and read by the Next route
 *   handlers under `/api/session/*`. Page scripts cannot read it.
 * - The access token and the CSRF token are module variables, never written to browser storage
 *   or to a script-readable cookie. A reload starts empty and `restoreSession()` gets a new
 *   access token from the cookie.
 * - Live updates use a 30 second Socket.IO ticket from the API instead of the access token.
 */

export const API_URL =
  process.env.NEXT_PUBLIC_API_URL ?? 'http://localhost:4000';

export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
    /** Field-keyed messages from the API's Zod pipe, for inline form errors. */
    readonly fieldErrors?: { field: string; message: string }[],
    /** Machine-readable code from the API (`detail.code`), for example `step_up_required`. */
    readonly code?: string,
  ) {
    super(message);
    this.name = 'ApiError';
  }
}

let accessToken: string | null = null;
let csrfToken: string | null = null;

/** In-memory session state. Nothing here survives a reload. */
export const session = {
  get access(): string | null {
    return accessToken;
  },
  clear(): void {
    accessToken = null;
    csrfToken = null;
  },
};

interface SessionBody {
  accessToken: string;
  csrfToken: string;
  user: unknown;
}

function adopt(body: SessionBody): void {
  accessToken = body.accessToken;
  csrfToken = body.csrfToken;
}

async function readError(response: Response): Promise<ApiError> {
  let message = `Request failed (${response.status})`;
  let fieldErrors: { field: string; message: string }[] | undefined;
  let code: string | undefined;

  try {
    const payload = (await response.json()) as {
      message?: string | string[];
      errors?: { field: string; message: string }[];
      detail?: { code?: string; message?: string } | string;
    };
    if (payload.detail && typeof payload.detail === 'object') {
      code = payload.detail.code;
      if (payload.detail.message && !payload.message) message = payload.detail.message;
    } else if (typeof payload.detail === 'string') {
      message = payload.detail;
    }
    if (Array.isArray(payload.message)) message = payload.message.join(', ');
    else if (payload.message) message = payload.message;
    fieldErrors = payload.errors;
  } catch {
    // Non-JSON error body; the status-based message stands.
  }
  return new ApiError(response.status, message, fieldErrors, code);
}

/** Sign in through the cookie proxy. Returns the user; the refresh token stays in the cookie. */
export async function signIn<U>(body: Record<string, unknown>): Promise<U> {
  const response = await fetch('/api/session/login', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  if (!response.ok) throw await readError(response);
  const data = (await response.json()) as SessionBody;
  adopt(data);
  return data.user as U;
}

/**
 * Single in-flight refresh.
 *
 * Without this, a page that fires six parallel requests on mount would trigger six
 * refreshes. Since the API rotates and revokes refresh tokens on every use, five of
 * them would present an already-revoked token and log the user out, so sharing one
 * promise is a correctness requirement, not an optimisation.
 */
let refreshInFlight: Promise<SessionBody | null> | null = null;

function refreshSession(): Promise<SessionBody | null> {
  if (refreshInFlight) return refreshInFlight;
  refreshInFlight = (async () => {
    try {
      const response = await fetch('/api/session/refresh', { method: 'POST' });
      if (!response.ok) {
        session.clear();
        return null;
      }
      const data = (await response.json()) as SessionBody;
      adopt(data);
      return data;
    } catch {
      return null;
    } finally {
      refreshInFlight = null;
    }
  })();
  return refreshInFlight;
}

/** Page load: trade the cookie for an access token. Returns the user, or null when signed out. */
export async function restoreSession<U>(): Promise<U | null> {
  const data = await refreshSession();
  return data ? (data.user as U) : null;
}

/** Revoke the session server-side and clear the cookies. Always clears local state. */
export async function signOut(): Promise<void> {
  try {
    await fetch('/api/session/logout', {
      method: 'POST',
      headers: csrfToken ? { 'x-csrf-token': csrfToken } : {},
    });
  } finally {
    session.clear();
  }
}

/** Ticket for the Socket.IO handshake: 30 seconds, single use, not a bearer token. */
export async function fetchSocketTicket(): Promise<string> {
  const data = await apiFetch<{ ticket: string }>('/auth/ws-ticket', { method: 'POST' });
  return data.ticket;
}

interface RequestOptions {
  method?: string;
  body?: unknown;
  /** Internal: prevents infinite recursion on a 401 after refreshing. */
  _retried?: boolean;
  signal?: AbortSignal;
  /** Public endpoint: send no credentials and never try to refresh a session. */
  anonymous?: boolean;
}

export async function apiFetch<T>(
  path: string,
  options: RequestOptions = {},
): Promise<T> {
  const { method = 'GET', body, _retried = false, signal, anonymous = false } = options;

  const headers: Record<string, string> = {};
  if (body !== undefined) headers['Content-Type'] = 'application/json';

  if (!anonymous && accessToken) headers.Authorization = `Bearer ${accessToken}`;

  const response = await fetch(`${API_URL}/api${path}`, {
    method,
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
    signal,
  });

  if (response.status === 401 && !_retried && !anonymous) {
    if (await refreshSession()) {
      return apiFetch<T>(path, { ...options, _retried: true });
    }
    // Refresh failed: the session is genuinely over.
    session.clear();
    if (typeof window !== 'undefined') window.location.href = '/login';
    throw new ApiError(401, 'Your session expired. Please sign in again.');
  }

  if (!response.ok) throw await readError(response);

  if (response.status === 204) return undefined as T;
  return (await response.json()) as T;
}

export const api = {
  get: <T>(path: string, signal?: AbortSignal) =>
    apiFetch<T>(path, { signal }),
  post: <T>(path: string, body?: unknown) =>
    apiFetch<T>(path, { method: 'POST', body }),
  put: <T>(path: string, body?: unknown) =>
    apiFetch<T>(path, { method: 'PUT', body }),
  patch: <T>(path: string, body?: unknown) =>
    apiFetch<T>(path, { method: 'PATCH', body }),
  delete: <T>(path: string) => apiFetch<T>(path, { method: 'DELETE' }),
  /** For public routes (password reset, invite accept): no credentials, no refresh. */
  anonymousPost: <T>(path: string, body?: unknown) =>
    apiFetch<T>(path, { method: 'POST', body, anonymous: true }),
};
