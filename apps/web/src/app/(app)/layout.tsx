'use client';

import { useEffect } from 'react';
import Link from 'next/link';
import { usePathname, useRouter } from 'next/navigation';
import { useAuth } from '@/lib/auth-context';
import { FlagsProvider } from '@/lib/flags';
import { Button, Spinner } from '@/components/ui';

const NAV = [
  { href: '/dashboard', label: 'Dashboard' },
  { href: '/events', label: 'Events' },
  { href: '/cameras', label: 'Cameras' },
  { href: '/triggers', label: 'Triggers' },
];

export default function AppLayout({ children }: { children: React.ReactNode }) {
  return (
    <FlagsProvider>
      <AppShell>{children}</AppShell>
    </FlagsProvider>
  );
}

function AppShell({ children }: { children: React.ReactNode }) {
  const { user, loading, logout, isPlatformAdmin } = useAuth();
  const router = useRouter();
  const pathname = usePathname();

  // Client-side gate for UX only. The API rejects unauthenticated requests regardless,
  // so this cannot be the security boundary — it just avoids rendering a shell that would
  // immediately fill with 401s.
  useEffect(() => {
    if (!loading && !user) router.replace('/login');
  }, [user, loading, router]);

  if (loading || !user) {
    return (
      <div className="grid min-h-screen place-items-center">
        <Spinner className="size-8 text-slate-400" />
      </div>
    );
  }

  const nav = isPlatformAdmin
    ? [
        ...NAV,
        { href: '/admin/models', label: 'AI models' },
        { href: '/admin/flags', label: 'Flags' },
        { href: '/admin/users', label: 'Users' },
      ]
    : NAV;

  return (
    <div className="min-h-screen">
      <header className="border-b border-slate-200 bg-white">
        <div className="mx-auto flex max-w-7xl items-center justify-between gap-6 px-4 py-3 sm:px-6">
          <div className="flex items-center gap-7">
            <Link
              href="/dashboard"
              className="text-base font-semibold tracking-tight text-slate-900"
            >
              VisionPilot
            </Link>
            <nav className="flex items-center gap-1">
              {nav.map((item) => {
                const active =
                  pathname === item.href || pathname.startsWith(`${item.href}/`);
                return (
                  <Link
                    key={item.href}
                    href={item.href}
                    className={`rounded-md px-3 py-1.5 text-sm font-medium transition-colors ${
                      active
                        ? 'bg-slate-100 text-slate-900'
                        : 'text-slate-600 hover:bg-slate-50 hover:text-slate-900'
                    }`}
                  >
                    {item.label}
                  </Link>
                );
              })}
            </nav>
          </div>

          <div className="flex items-center gap-3">
            <div className="hidden text-right sm:block">
              <p className="text-sm text-slate-800">{user.email}</p>
              <p className="text-xs text-slate-500">
                {user.role.toLowerCase()}
                {isPlatformAdmin && ' · platform admin'}
              </p>
            </div>
            <Button variant="secondary" onClick={logout}>
              Sign out
            </Button>
          </div>
        </div>
      </header>

      <main className="mx-auto max-w-7xl px-4 py-7 sm:px-6">{children}</main>
    </div>
  );
}
