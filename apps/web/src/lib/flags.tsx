'use client';

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from 'react';
import { api } from './api';
import { useAuth } from './auth-context';

/** How often the resolved map is refreshed. The server caches for 30 seconds. */
const REFRESH_MS = 60_000;

interface FlagsState {
  flags: Record<string, boolean>;
  /** True until the first response (or failure) arrives. */
  loading: boolean;
  refresh: () => Promise<void>;
}

const FlagsContext = createContext<FlagsState | null>(null);

/**
 * Holds the resolved flag map for the signed-in user, from `GET /api/flags`.
 *
 * The map contains only key to boolean pairs, never rules. It is a UI convenience: the API
 * enforces the same flags on gated routes, so editing this state in the browser reveals
 * nothing and grants nothing.
 */
export function FlagsProvider({ children }: { children: ReactNode }) {
  const { user } = useAuth();
  const [flags, setFlags] = useState<Record<string, boolean>>({});
  const [loading, setLoading] = useState(true);

  const refresh = useCallback(async () => {
    try {
      const data = await api.get<{ flags: Record<string, boolean> }>('/flags');
      setFlags(data.flags);
    } catch {
      // Keep the last known map. A failed refresh must not blank the UI.
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!user) return;
    void refresh();
    const timer = window.setInterval(() => void refresh(), REFRESH_MS);
    return () => window.clearInterval(timer);
  }, [user, refresh]);

  const value = useMemo(() => ({ flags, loading, refresh }), [flags, loading, refresh]);
  return <FlagsContext.Provider value={value}>{children}</FlagsContext.Provider>;
}

export function useFlags(): FlagsState {
  const context = useContext(FlagsContext);
  if (!context) throw new Error('useFlags must be used inside a FlagsProvider');
  return context;
}

/**
 * `{ enabled, loading }` for one flag. A flag missing from the map is off.
 */
export function useFlag(key: string): { enabled: boolean; loading: boolean } {
  const { flags, loading } = useFlags();
  return { enabled: flags[key] === true, loading };
}
