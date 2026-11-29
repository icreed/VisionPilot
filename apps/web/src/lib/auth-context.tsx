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
import { api, restoreSession, signIn, signOut } from './api';
import type { AuthUser } from './types';

interface AuthState {
  user: AuthUser | null;
  /** True until the initial session check resolves. */
  loading: boolean;
  login: (credentials: LoginCredentials) => Promise<void>;
  logout: () => Promise<void>;
  /** Re-read the signed-in user, for example after enrolling in two-factor. */
  refreshUser: () => Promise<void>;
  isPlatformAdmin: boolean;
  canManage: boolean;
}

export interface LoginCredentials {
  email: string;
  password: string;
  stepUpToken?: string;
  totpCode?: string;
  recoveryCode?: string;
}

const AuthContext = createContext<AuthState | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<AuthUser | null>(null);
  const [loading, setLoading] = useState(true);
  const router = useRouter();

  // Resolve the session once on mount. The access token is memory only, so a reload always
  // starts by trading the httpOnly cookie for a new one. Role changes and deactivation take
  // effect here because the API re-reads the user on every refresh.
  useEffect(() => {
    let cancelled = false;

    (async () => {
      try {
        const restored = await restoreSession<AuthUser>();
        if (!cancelled) setUser(restored);
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();

    return () => {
      cancelled = true;
    };
  }, []);

  const login = useCallback(
    async (credentials: LoginCredentials) => {
      const signedIn = await signIn<AuthUser>({
        email: credentials.email,
        password: credentials.password,
        stepUpToken: credentials.stepUpToken,
        totpCode: credentials.totpCode,
        recoveryCode: credentials.recoveryCode,
      });
      setUser(signedIn);
      // An admin who has not enrolled in two-factor can only reach the enrolment page.
      router.push(signedIn.twoFactorRequired ? '/settings/security' : '/dashboard');
    },
    [router],
  );

  const refreshUser = useCallback(async () => {
    setUser(await api.get<AuthUser>('/auth/me'));
  }, []);

  const logout = useCallback(async () => {
    try {
      await signOut();
    } catch (error) {
      // A failed revoke must not trap the user in a signed-in UI.
      console.error(error);
    } finally {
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
        refreshUser,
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
