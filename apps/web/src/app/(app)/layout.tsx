'use client';

import { useEffect } from 'react';
import Link from 'next/link';
import { usePathname, useRouter } from 'next/navigation';
import { useAuth } from '@/lib/auth-context';
import { BrowserCameraProvider } from '@/lib/browser-camera';
import { FlagsProvider, useFlags } from '@/lib/flags';
import { Button, Spinner } from '@/components/ui';

const NAV = [
  { href: '/dashboard', label: 'Dashboard' },
  { href: '/events', label: 'Events' },
  { href: '/cameras', label: 'Cameras' },
  { href: '/triggers', label: 'Triggers' },
];
const DEVICES_NAV = { href: '/devices', label: 'Devices' };
const CONNECTORS_NAV = { href: '/connectors', label: 'Connectors' };
const RULES_NAV = { href: '/rules', label: 'Rules' };
const SENSORS_NAV = { href: '/sensors', label: 'Sensors' };
const INCIDENTS_NAV = { href: '/incidents', label: 'Incidents' };
const SECURITY_NAV = { href: '/settings/security', label: 'Security' };
const TEAM_NAV = { href: '/settings/team', label: 'Team' };
const USAGE_NAV = { href: '/settings/usage', label: 'Usage' };
const DEVELOPERS_NAV = { href: '/settings/developers', label: 'Developers' };
const DATA_NAV = { href: '/settings/data', label: 'Data and privacy' };
const NOTIFICATIONS_NAV = { href: '/settings/notifications', label: 'Notifications' };

export default function AppLayout({ children }: { children: React.ReactNode }) {
  return (
    <FlagsProvider>
      <BrowserCameraProvider>
        <AppShell>{children}</AppShell>
      </BrowserCameraProvider>
    </FlagsProvider>
  );
}

function AppShell({ children }: { children: React.ReactNode }) {
  const { user, loading, logout, isPlatformAdmin, canManage } = useAuth();
  const router = useRouter();
  const pathname = usePathname();
  const { flags } = useFlags();
  // Both must be on: the feature flag for the module, the UI flag for its nav entry.
  const showDevices = flags['feature.devices'] === true && flags['ui.nav.devices'] !== false;
  const showConnectors = flags['feature.connector'] === true;
  const showRules = flags['feature.rules_engine'] === true;

  // Client-side gate for UX only. The API rejects unauthenticated requests regardless,
  // so this cannot be the security boundary — it just avoids rendering a shell that would
  // immediately fill with 401s.
  useEffect(() => {
    if (!loading && !user) router.replace('/login');
    // An admin role without two-factor may only use the enrolment page; the API enforces it.
    if (user?.twoFactorRequired && pathname !== '/settings/security') {
      router.replace('/settings/security');
    }
  }, [user, loading, router, pathname]);

  if (loading || !user) {
    return (
      <div className="grid min-h-screen place-items-center">
        <Spinner className="size-8 text-slate-400" />
      </div>
    );
  }

  const showSecurity =
    flags['feature.email_verification'] === true || flags['feature.two_factor'] === true;
  const showNotifications =
    flags['feature.push'] === true ||
    flags['feature.voice'] === true ||
    flags['feature.oncall'] === true ||
    flags['feature.quiet_hours'] === true ||
    flags['feature.channel_prefs'] === true;
  const showUsage = flags['feature.metering'] === true || flags['feature.billing'] === true;
  const showDevelopers =
    canManage &&
    (flags['feature.public_api'] === true || flags['feature.outbound_webhooks'] === true);
  const showData =
    canManage &&
    (flags['feature.retention_settings'] === true ||
      flags['feature.tenant_export'] === true ||
      flags['feature.tenant_deletion'] === true ||
      flags['feature.consent_notices'] === true);
  const base = [
    ...NAV,
    ...(showDevices ? [DEVICES_NAV] : []),
    ...(showConnectors ? [CONNECTORS_NAV] : []),
    ...(showRules ? [RULES_NAV, SENSORS_NAV] : []),
    ...(flags['feature.incidents'] === true ? [INCIDENTS_NAV] : []),
    ...(showNotifications ? [NOTIFICATIONS_NAV] : []),
    ...(showUsage ? [USAGE_NAV] : []),
    ...(showSecurity ? [SECURITY_NAV] : []),
    ...(showDevelopers ? [DEVELOPERS_NAV] : []),
    ...(showData ? [DATA_NAV] : []),
    ...(canManage && flags['feature.invites'] === true ? [TEAM_NAV] : []),
  ];
  const showAdminBilling =
    flags['feature.quotas'] === true ||
    flags['feature.metering'] === true ||
    flags['feature.cost_tracking'] === true ||
    flags['feature.billing'] === true;
  const nav = isPlatformAdmin
    ? [
        ...base,
        { href: '/admin/models', label: 'AI models' },
        { href: '/admin/flags', label: 'Flags' },
        { href: '/admin/users', label: 'Users' },
        ...(showAdminBilling ? [{ href: '/admin/billing', label: 'Plans and cost' }] : []),
        ...(flags['feature.tenant_deletion'] === true
          ? [{ href: '/admin/compliance', label: 'Compliance' }]
          : []),
      ]
    : base;

  return (
    <div className="min-h-screen">
      <header className="border-b border-slate-200 bg-white">
        <div className="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-x-6 gap-y-2 px-4 py-3 sm:px-6">
          <div className="flex min-w-0 flex-1 items-center gap-4 sm:gap-7">
            <Link
              href="/dashboard"
              className="text-base font-semibold tracking-tight text-slate-900"
            >
              VisionPilot
            </Link>
            <nav className="flex items-center gap-1 overflow-x-auto" aria-label="Main">
              {nav.map((item) => {
                const active =
                  pathname === item.href || pathname.startsWith(`${item.href}/`);
                return (
                  <Link
                    key={item.href}
                    href={item.href}
                    className={`shrink-0 rounded-md px-3 py-2 text-sm font-medium transition-colors sm:py-1.5 ${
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

      <main className="mx-auto max-w-7xl px-4 py-5 sm:px-6 sm:py-7">{children}</main>
    </div>
  );
}
