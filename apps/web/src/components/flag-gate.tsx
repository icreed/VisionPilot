'use client';

import type { ReactNode } from 'react';
import { useFlag } from '@/lib/flags';

/**
 * Renders `children` when the flag is on, `fallback` when it is off, and `loadingFallback`
 * (nothing by default) while the first flag response is pending.
 *
 * Convenience only. The backend enforces the flag on the matching routes.
 */
export function FlagGate({
  flag,
  children,
  fallback = null,
  loadingFallback = null,
}: {
  flag: string;
  children: ReactNode;
  fallback?: ReactNode;
  loadingFallback?: ReactNode;
}) {
  const { enabled, loading } = useFlag(flag);
  if (loading) return <>{loadingFallback}</>;
  return <>{enabled ? children : fallback}</>;
}
