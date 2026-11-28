'use client';

import { useCallback, useEffect, useState } from 'react';
import Link from 'next/link';
import { api } from '@/lib/api';
import { useAuth } from '@/lib/auth-context';
import { formatRelative } from '@/lib/format';
import { Alert, Button, Card, EmptyState, Spinner, StatusBadge } from '@/components/ui';
import { InstallerWarnings, RelayStateBadge, TrustBadge } from '@/components/device-parts';
import type { Device, Page } from '@/lib/types';

const PAGE_SIZE = 25;

export default function DevicesPage() {
  const { canManage } = useAuth();
  const [devices, setDevices] = useState<Device[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadingMore, setLoadingMore] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async (after: string | null) => {
    const query = new URLSearchParams({ limit: String(PAGE_SIZE) });
    if (after) query.set('cursor', after);
    try {
      const page = await api.get<Page<Device>>(`/devices?${query.toString()}`);
      setDevices((current) => (after ? [...current, ...page.items] : page.items));
      setCursor(page.nextCursor);
      setError(null);
    } catch (exception) {
      setError(
        exception instanceof Error ? exception.message : 'Could not load devices.',
      );
    }
  }, []);

  useEffect(() => {
    void load(null).finally(() => setLoading(false));
  }, [load]);

  const more = async () => {
    setLoadingMore(true);
    await load(cursor);
    setLoadingMore(false);
  };

  if (loading) {
    return (
      <div className="grid place-items-center py-24">
        <Spinner className="size-8 text-slate-400" />
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold text-slate-900">Devices</h1>
          <p className="mt-1 text-sm text-slate-500">
            Relays and switches that triggers can act on.
          </p>
        </div>
        {canManage && (
          <Link href="/devices/new">
            <Button>Add device</Button>
          </Link>
        )}
      </div>

      <InstallerWarnings />
      {error && <Alert tone="danger">{error}</Alert>}

      <Card>
        {devices.length === 0 ? (
          <EmptyState
            title="No devices yet"
            description="Add a VisionPilot relay or register a supported third-party switch."
            action={
              canManage ? (
                <Link href="/devices/new">
                  <Button>Add your first device</Button>
                </Link>
              ) : undefined
            }
          />
        ) : (
          <ul className="divide-y divide-slate-100">
            {devices.map((device) => (
              <li key={device.id}>
                <Link
                  href={`/devices/${device.id}`}
                  className="flex flex-wrap items-center justify-between gap-3 px-4 py-4 hover:bg-slate-50 sm:px-5"
                >
                  <div className="min-w-0">
                    <p className="truncate text-sm font-medium text-slate-900">
                      {device.name}
                    </p>
                    <p className="mt-0.5 text-xs text-slate-500">
                      {device.kind.toLowerCase().replace(/_/g, ' ')}
                      {device.lastSeenAt
                        ? ` · seen ${formatRelative(device.lastSeenAt)}`
                        : ' · never seen'}
                    </p>
                  </div>
                  <div className="flex flex-wrap items-center gap-2">
                    <TrustBadge device={device} />
                    <RelayStateBadge device={device} />
                    <StatusBadge status={device.status} />
                  </div>
                </Link>
              </li>
            ))}
          </ul>
        )}
      </Card>

      {cursor && (
        <div className="flex justify-center">
          <Button variant="secondary" onClick={more} disabled={loadingMore}>
            {loadingMore ? 'Loading...' : 'Load more'}
          </Button>
        </div>
      )}
    </div>
  );
}
