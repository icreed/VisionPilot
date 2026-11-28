/**
 * API client.
 *
 * Token storage: sessionStorage, deliberately rather than localStorage — it dies with
 * the tab, which limits exposure on shared machines (a real concern for a security
 * console sitting in a guard room).
 *
 * KNOWN LIMITATION, tracked for hardening before production: tokens readable from JS
 * means an XSS bug becomes a session compromise. The fix is a thin Next route-handler
 * proxy that keeps the refresh token in an httpOnly cookie and mints short-lived
 * WebSocket tickets, so no token is ever exposed to page scripts. That is a
 * self-contained change to this file plus a handful of route handlers; it was left out
 * of the first slice to keep the surface small, not because it is optional.
 */

const ACCESS_KEY = 'vp.access';
const REFRESH_KEY = 'vp.refresh';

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

export const tokens = {
  get access(): string | null {
    if (typeof window === 'undefined') return null;
    return window.sessionStorage.getItem(ACCESS_KEY);
  },
  get refresh(): string | null {
    if (typeof window === 'undefined') return null;
    return window.sessionStorage.getItem(REFRESH_KEY);
  },
  set(access: string, refresh: string): void {
    window.sessionStorage.setItem(ACCESS_KEY, access);
    window.sessionStorage.setItem(REFRESH_KEY, refresh);
  },
  clear(): void {
    window.sessionStorage.removeItem(ACCESS_KEY);
    window.sessionStorage.removeItem(REFRESH_KEY);
  },
};

/**
 * Single in-flight refresh.
 *
 * Without this, a page that fires six parallel requests on mount would trigger six
 * refreshes. Since the API rotates and revokes refresh tokens on every use, five of
 * them would present an already-revoked token and log the user out — so sharing one
 * promise is a correctness requirement, not an optimisation.
 */
let refreshInFlight: Promise<boolean> | null = null;

async function refreshTokens(): Promise<boolean> {
  if (refreshInFlight) return refreshInFlight;

  refreshInFlight = (async () => {
    const refresh = tokens.refresh;
    if (!refresh) return false;

    try {
      const response = await fetch(`${API_URL}/api/auth/refresh`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ refreshToken: refresh }),
      });
      if (!response.ok) {
        tokens.clear();
        return false;
      }
      const data = (await response.json()) as {
        accessToken: string;
        refreshToken: string;
      };
      tokens.set(data.accessToken, data.refreshToken);
      return true;
    } catch {
      return false;
    } finally {
      refreshInFlight = null;
    }
  })();

  return refreshInFlight;
}

interface RequestOptions {
  method?: string;
  body?: unknown;
  /** Internal: prevents infinite recursion on a 401 after refreshing. */
  _retried?: boolean;
  signal?: AbortSignal;
}

export async function apiFetch<T>(
  path: string,
  options: RequestOptions = {},
): Promise<T> {
  const { method = 'GET', body, _retried = false, signal } = options;

  const headers: Record<string, string> = {};
  if (body !== undefined) headers['Content-Type'] = 'application/json';

  const access = tokens.access;
  if (access) headers.Authorization = `Bearer ${access}`;

  const response = await fetch(`${API_URL}/api${path}`, {
    method,
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
    signal,
  });

  if (response.status === 401 && !_retried && tokens.refresh) {
    if (await refreshTokens()) {
      return apiFetch<T>(path, { ...options, _retried: true });
    }
    // Refresh failed — the session is genuinely over.
    tokens.clear();
    if (typeof window !== 'undefined') window.location.href = '/login';
    throw new ApiError(401, 'Your session expired. Please sign in again.');
  }

  if (!response.ok) {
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
      }
      if (Array.isArray(payload.message)) message = payload.message.join(', ');
      else if (payload.message) message = payload.message;
      fieldErrors = payload.errors;
    } catch {
      // Non-JSON error body; the status-based message stands.
    }

    throw new ApiError(response.status, message, fieldErrors, code);
  }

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
};
