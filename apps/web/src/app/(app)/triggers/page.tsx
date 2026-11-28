'use client';

import { useEffect, useState } from 'react';
import Link from 'next/link';
import { api } from '@/lib/api';
import { useAuth } from '@/lib/auth-context';
import { formatDuration } from '@/lib/format';
import {
  Alert,
  Badge,
  Button,
  Card,
  EmptyState,
  Spinner,
  TierBadge,
  Toggle,
} from '@/components/ui';
import type { Trigger } from '@/lib/types';

export default function TriggersPage() {
  const { canManage } = useAuth();
  const [triggers, setTriggers] = useState<Trigger[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const load = async () => {
    try {
      setTriggers((await api.get<{ items: Trigger[] }>('/triggers')).items);
      setError(null);
    } catch (exception) {
      setError(
        exception instanceof Error ? exception.message : 'Could not load triggers.',
      );
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void load();
  }, []);

  const toggle = async (trigger: Trigger, enabled: boolean) => {
    // Optimistic: a pause toggle should feel instant, and it is trivially reversible.
    setTriggers((current) =>
      current.map((t) => (t.id === trigger.id ? { ...t, enabled } : t)),
    );
    try {
      await api.patch(`/triggers/${trigger.id}`, { enabled });
    } catch (exception) {
      setTriggers((current) =>
        current.map((t) =>
          t.id === trigger.id ? { ...t, enabled: !enabled } : t,
        ),
      );
      setError(
        exception instanceof Error ? exception.message : 'Could not update the trigger.',
      );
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
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-xl font-semibold text-slate-900">Triggers</h1>
          <p className="mt-1 text-sm text-slate-500">
            A trigger is a monitoring rule plus what happens when it matches.
          </p>
        </div>
        {canManage && (
          <Link href="/triggers/new">
            <Button>New trigger</Button>
          </Link>
        )}
      </div>

      {error && <Alert tone="danger">{error}</Alert>}

      {triggers.length === 0 ? (
        <Card>
          <EmptyState
            title="No triggers yet"
            description="Pick a monitoring activity, add your own context, and choose what should happen when VisionPilot AI finds a match."
            action={
              canManage ? (
                <Link href="/triggers/new">
                  <Button>Create your first trigger</Button>
                </Link>
              ) : undefined
            }
          />
        </Card>
      ) : (
        <div className="space-y-3">
          {triggers.map((trigger) => (
            <Card key={trigger.id} className="px-5 py-4">
              <div className="flex items-start justify-between gap-4">
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-2.5">
                    <Link
                      href={`/triggers/${trigger.id}`}
                      className="text-sm font-medium text-slate-900 hover:text-blue-600"
                    >
                      {trigger.name}
                    </Link>
                    {!trigger.enabled && <Badge tone="neutral">paused</Badge>}
                    {trigger.actions.length === 0 && (
                      <Badge tone="danger">no actions</Badge>
                    )}
                  </div>

                  <p className="mt-1 text-xs text-slate-500">
                    {trigger.source?.name ?? 'Unknown camera'}
                    {trigger.zones.length > 0 &&
                      ` · ${trigger.zones.map((z) => z.name).join(', ')}`}
                    {' · '}
                    cooldown {formatDuration(trigger.cooldownSeconds)}
                    {trigger.schedule?.ranges?.[0] &&
                      ` · ${trigger.schedule.ranges[0].from}–${trigger.schedule.ranges[0].to}`}
                  </p>

                  {trigger.contextPrompt && (
                    <p className="mt-2 border-l-2 border-slate-200 pl-2.5 text-xs text-slate-600 italic">
                      “{trigger.contextPrompt}”
                    </p>
                  )}

                  {trigger.actions.length > 0 && (
                    <div className="mt-2.5 flex flex-wrap items-center gap-1.5">
                      {trigger.actions.map((action) => (
                        <span
                          key={action.id}
                          className="inline-flex items-center gap-1.5 rounded-md bg-slate-100 px-2 py-0.5 text-xs text-slate-700"
                        >
                          {action.type.toLowerCase()}
                          {action.tier !== 'NOTIFY' && (
                            <TierBadge tier={action.tier} />
                          )}
                        </span>
                      ))}
                    </div>
                  )}
                </div>

                <div className="flex shrink-0 flex-col items-end gap-2">
                  {canManage && (
                    <Toggle
                      label={`Enable ${trigger.name}`}
                      checked={trigger.enabled}
                      onChange={(value) => toggle(trigger, value)}
                    />
                  )}
                  <span className="text-xs text-slate-400">
                    {trigger.eventCount ?? 0} events
                  </span>
                </div>
              </div>
            </Card>
          ))}
        </div>
      )}
    </div>
  );
}
