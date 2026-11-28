'use client';

import { useCallback, useEffect, useState } from 'react';
import { api } from '@/lib/api';
import { useAuth } from '@/lib/auth-context';
import { formatDateTime, formatRelative } from '@/lib/format';
import { FlagGate } from '@/components/flag-gate';
import { Alert, Badge, Button, Card, EmptyState, Modal, Select, Spinner } from '@/components/ui';
import {
  ARMING_MODES,
  type ArmingMode,
  type Page,
  type Sensor,
  type SensorHistoryItem,
} from '@/lib/types';

const PAGE_SIZE = 25;

export default function SensorsPage() {
  return (
    <FlagGate
      flag="feature.rules_engine"
      loadingFallback={
        <div className="grid place-items-center py-24">
          <Spinner className="size-8 text-slate-400" />
        </div>
      }
      fallback={<Alert tone="warning">Sensor inputs are not enabled for this account.</Alert>}
    >
      <SensorsView />
    </FlagGate>
  );
}

function errorText(exception: unknown, fallback: string): string {
  return exception instanceof Error ? exception.message : fallback;
}

function History({ sensor, onClose }: { sensor: Sensor | null; onClose: () => void }) {
  const [items, setItems] = useState<SensorHistoryItem[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const id = sensor?.id ?? null;

  const load = useCallback(
    async (after: string | null) => {
      if (!id) return;
      const query = new URLSearchParams({ limit: String(PAGE_SIZE) });
      if (after) query.set('cursor', after);
      setLoading(true);
      try {
        const page = await api.get<Page<SensorHistoryItem>>(
          `/sensors/${id}/history?${query.toString()}`,
        );
        setItems((current) => (after ? [...current, ...page.items] : page.items));
        setCursor(page.nextCursor);
        setError(null);
      } catch (e) {
        setError(errorText(e, 'Could not load history.'));
      } finally {
        setLoading(false);
      }
    },
    [id],
  );

  useEffect(() => {
    setItems([]);
    setCursor(null);
    void load(null);
  }, [load]);

  return (
    <Modal
      open={sensor !== null}
      onClose={onClose}
      title={sensor ? `${sensor.name} history` : 'History'}
      footer={<Button onClick={onClose}>Close</Button>}
    >
      <div className="space-y-3">
        {error && <Alert tone="danger">{error}</Alert>}
        {items.length === 0 && !loading && !error && (
          <p className="text-sm text-slate-500">No changes recorded.</p>
        )}
        <ul className="divide-y divide-slate-100 text-sm">
          {items.map((item) => (
            <li key={item.id} className="flex items-center justify-between py-2">
              <Badge tone={item.active ? 'warning' : 'neutral'}>
                {item.active ? 'active' : 'inactive'}
              </Badge>
              <span className="text-xs text-slate-500">{formatDateTime(item.at)}</span>
            </li>
          ))}
        </ul>
        {loading && <Spinner className="size-5 text-slate-400" />}
        {cursor && !loading && (
          <Button variant="secondary" onClick={() => void load(cursor)}>
            Load more
          </Button>
        )}
      </div>
    </Modal>
  );
}

function SensorsView() {
  const { canManage } = useAuth();
  const [items, setItems] = useState<Sensor[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadingMore, setLoadingMore] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [selected, setSelected] = useState<Sensor | null>(null);

  const load = useCallback(async (after: string | null) => {
    const query = new URLSearchParams({ limit: String(PAGE_SIZE) });
    if (after) query.set('cursor', after);
    try {
      const page = await api.get<Page<Sensor>>(`/sensors?${query.toString()}`);
      setItems((current) => (after ? [...current, ...page.items] : page.items));
      setCursor(page.nextCursor);
      setError(null);
    } catch (e) {
      setError(errorText(e, 'Could not load sensors.'));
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

  const setMode = async (sensor: Sensor, value: string) => {
    try {
      const updated = await api.patch<Sensor>(`/sensors/${sensor.id}`, {
        armingModeOnActive: value === '' ? null : (value as ArmingMode),
      });
      setItems((current) => current.map((s) => (s.id === updated.id ? updated : s)));
    } catch (e) {
      setError(errorText(e, 'Could not update the sensor.'));
    }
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
      <div>
        <h1 className="text-xl font-semibold text-slate-900">Sensors</h1>
        <p className="mt-1 text-sm text-slate-500">
          Door contacts, motion sensors and smoke detectors reported by your devices.
        </p>
      </div>

      {error && <Alert tone="danger">{error}</Alert>}

      <Card>
        {items.length === 0 ? (
          <EmptyState
            title="No sensors yet"
            description="Sensors appear after a device reports its first input."
          />
        ) : (
          <ul className="divide-y divide-slate-100">
            {items.map((sensor) => (
              <li
                key={sensor.id}
                className="flex flex-wrap items-center justify-between gap-3 px-4 py-4 sm:px-5"
              >
                <div className="min-w-0">
                  <p className="truncate text-sm font-medium text-slate-900">{sensor.name}</p>
                  <p className="mt-0.5 text-xs text-slate-500">
                    {sensor.kind.toLowerCase()}
                    {sensor.lastChangedAt ? ` · changed ${formatRelative(sensor.lastChangedAt)}` : ''}
                    {sensor.lastSeenAt ? ` · seen ${formatRelative(sensor.lastSeenAt)}` : ''}
                  </p>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  <Badge tone={sensor.active ? 'warning' : 'neutral'}>
                    {sensor.active ? 'active' : 'inactive'}
                  </Badge>
                  <Select
                    aria-label={`Arming mode when ${sensor.name} is active`}
                    value={sensor.armingModeOnActive ?? ''}
                    disabled={!canManage}
                    onChange={(e) => void setMode(sensor, e.target.value)}
                  >
                    <option value="">No mode change</option>
                    {ARMING_MODES.map((mode) => (
                      <option key={mode} value={mode}>
                        Set {mode.toLowerCase()}
                      </option>
                    ))}
                  </Select>
                  <Button variant="secondary" onClick={() => setSelected(sensor)}>
                    History
                  </Button>
                </div>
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

      <History sensor={selected} onClose={() => setSelected(null)} />
    </div>
  );
}
