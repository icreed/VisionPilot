'use client';

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useState,
  type ReactNode,
} from 'react';
import { useRouter } from 'next/navigation';
import { api, tokens, ApiError } from './api';
import type { AuthUser } from './types';

interface AuthState {
  user: AuthUser | null;
  /** True until the initial session check resolves. */
  loading: boolean;
  login: (email: string, password: string, stepUpToken?: string) => Promise<void>;
  logout: () => Promise<void>;
  isPlatformAdmin: boolean;
  canManage: boolean;
}

const AuthContext = createContext<AuthState | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<AuthUser | null>(null);
  const [loading, setLoading] = useState(true);
  const router = useRouter();

  // Resolve the session once on mount. `/auth/me` re-reads the user server-side, so a
  // role change or deactivation takes effect on the next page load rather than
  // persisting in a stale client-side copy.
  useEffect(() => {
    let cancelled = false;

    (async () => {
      if (!tokens.access && !tokens.refresh) {
        setLoading(false);
        return;
      }
      try {
        const me = await api.get<AuthUser>('/auth/me');
        if (!cancelled) setUser(me);
      } catch {
        tokens.clear();
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();

    return () => {
      cancelled = true;
    };
  }, []);

  const login = useCallback(
    async (email: string, password: string, stepUpToken?: string) => {
      const result = await api.post<{
        accessToken: string;
        refreshToken: string;
        user: AuthUser;
      }>('/auth/login', { email, password, stepUpToken });

      tokens.set(result.accessToken, result.refreshToken);
      setUser(result.user);
      router.push('/dashboard');
    },
    [router],
  );

  const logout = useCallback(async () => {
    const refresh = tokens.refresh;
    try {
      // Revoke server-side so a copied refresh token cannot outlive the session.
      if (refresh) await api.post('/auth/logout', { refreshToken: refresh });
    } catch (error) {
      // A failed revoke must not trap the user in a signed-in UI.
      if (!(error instanceof ApiError)) console.error(error);
    } finally {
      tokens.clear();
      setUser(null);
      router.push('/login');
    }
  }, [router]);

  return (
    <AuthContext.Provider
      value={{
        user,
        loading,
        login,
        logout,
        isPlatformAdmin: user?.platformRole === 'PLATFORM_ADMIN',
        // Mirrors the API's RolesGuard, where OWNER subsumes ADMIN. Hiding controls a
        // MEMBER cannot use is a UX nicety; the API is still the enforcement point.
        canManage: user?.role === 'OWNER' || user?.role === 'ADMIN',
      }}
    >
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth(): AuthState {
  const context = useContext(AuthContext);
  if (!context) throw new Error('useAuth must be used inside an AuthProvider');
  return context;
}
