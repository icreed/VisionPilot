'use client';

import { useCallback, useEffect, useState } from 'react';
import Link from 'next/link';
import { useParams, useRouter } from 'next/navigation';
import { ApiError, api } from '@/lib/api';
import { useAuth } from '@/lib/auth-context';
import {
  TriggerBuilder,
  draftFromTrigger,
  type DraftAction,
  type TriggerDraft,
} from '@/components/trigger-builder';
import { Alert, Button, Spinner } from '@/components/ui';
import type {
  ActionDescriptor,
  CameraSource,
  PresetDescriptor,
  Trigger,
} from '@/lib/types';

export default function TriggerDetailPage() {
  const params = useParams<{ id: string }>();
  const router = useRouter();
  const { canManage } = useAuth();

  const [trigger, setTrigger] = useState<Trigger | null>(null);
  const [draft, setDraft] = useState<TriggerDraft | null>(null);
  const [presets, setPresets] = useState<PresetDescriptor[]>([]);
  const [actionCatalog, setActionCatalog] = useState<ActionDescriptor[]>([]);
  const [sources, setSources] = useState<CameraSource[]>([]);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({});

  const load = useCallback(async () => {
    try {
      const [detail, catalog, sourceList] = await Promise.all([
        api.get<Trigger>(`/triggers/${params.id}`),
        api.get<{ presets: PresetDescriptor[]; actions: ActionDescriptor[] }>(
          '/catalog',
        ),
        api.get<{ items: CameraSource[] }>('/sources'),
      ]);
      setTrigger(detail);
      setDraft(draftFromTrigger(detail));
      setPresets(catalog.presets);
      setActionCatalog(catalog.actions);
      setSources(sourceList.items);
      setError(null);
    } catch (exception) {
      setError(
        exception instanceof Error ? exception.message : 'Could not load the trigger.',
      );
    } finally {
      setLoading(false);
    }
  }, [params.id]);

  useEffect(() => {
    void load();
  }, [load]);

  const save = async () => {
    if (!draft || !trigger) return;

    setSaving(true);
    setSaved(false);
    setError(null);
    setFieldErrors({});

    try {
      await api.patch(`/triggers/${trigger.id}`, {
        name: draft.name.trim(),
        contextPrompt: draft.contextPrompt.trim() || null,
        config: draft.config,
        confidenceThreshold: draft.confidenceThreshold,
        cooldownSeconds: draft.cooldownSeconds,
        schedule: draft.schedule,
        zoneIds: draft.zoneIds,
        enabled: draft.enabled,
      });

      await syncActions(trigger, draft.actions);
      await load();
      setSaved(true);
    } catch (exception) {
      if (exception instanceof ApiError) {
        setError(exception.message);
        if (exception.fieldErrors) {
          setFieldErrors(
            Object.fromEntries(
              exception.fieldErrors.map((e) => [e.field, e.message]),
            ),
          );
        }
      } else {
        setError('Could not save the trigger.');
      }
    } finally {
      setSaving(false);
    }
  };

  const remove = async () => {
    if (!window.confirm(`Delete "${trigger?.name}"? Its event history is kept.`)) {
      return;
    }
    await api.delete(`/triggers/${params.id}`);
    router.push('/triggers');
  };

  if (loading) {
    return (
      <div className="grid place-items-center py-24">
        <Spinner className="size-8 text-slate-400" />
      </div>
    );
  }

  if (!trigger || !draft) {
    return <Alert tone="danger">{error ?? 'Trigger not found.'}</Alert>;
  }

  return (
    <div className="mx-auto max-w-3xl space-y-6">
      <div>
        <Link href="/triggers" className="text-sm text-slate-500 hover:text-slate-700">
          ← Triggers
        </Link>
        <div className="mt-2 flex items-start justify-between gap-4">
          <h1 className="text-xl font-semibold text-slate-900">{trigger.name}</h1>
          <div className="flex items-center gap-2">
            <Link href={`/events?triggerId=${trigger.id}`}>
              <Button variant="secondary">View events</Button>
            </Link>
            {canManage && (
              <Button variant="secondary" onClick={remove} className="text-red-600">
                Delete
              </Button>
            )}
          </div>
        </div>
      </div>

      {error && <Alert tone="danger">{error}</Alert>}
      {saved && <Alert tone="success">Changes saved.</Alert>}

      <TriggerBuilder
        draft={draft}
        onChange={(next) => {
          setDraft(next);
          setSaved(false);
        }}
        presets={presets}
        actions={actionCatalog}
        sources={sources}
        fieldErrors={fieldErrors}
        lockPreset
      />

      {canManage && (
        <div className="sticky bottom-4 flex items-center justify-end gap-2 rounded-xl border border-slate-200 bg-white px-5 py-3.5 shadow-lg">
          <Button variant="secondary" onClick={() => void load()} disabled={saving}>
            Discard changes
          </Button>
          <Button onClick={save} loading={saving}>
            Save changes
          </Button>
        </div>
      )}
    </div>
  );
}

/**
 * Reconcile the edited action list against what is stored.
 *
 * Actions are matched by position rather than id because the builder works with plain
 * drafts that have no id once reordered. Delete-then-recreate would be simpler but would
 * orphan the ActionDelivery history that proves whether past alerts were sent — so
 * existing rows are patched in place and only the surplus is removed.
 */
async function syncActions(trigger: Trigger, drafts: DraftAction[]): Promise<void> {
  const existing = [...trigger.actions].sort((a, b) => a.position - b.position);

  for (let index = 0; index < drafts.length; index++) {
    const draft = drafts[index]!;
    const current = existing[index];

    if (current && current.type === draft.type) {
      await api.patch(`/triggers/${trigger.id}/actions/${current.id}`, {
        config: draft.config,
        includeThumbnail: draft.includeThumbnail,
        includeClip: draft.includeClip,
        escalateAfterSeconds: draft.escalateAfterSeconds,
        position: index,
      });
      continue;
    }

    // Type changed at this slot, or there is no row yet: the old one cannot be reused.
    if (current) {
      await api.delete(`/triggers/${trigger.id}/actions/${current.id}`);
    }
    await api.post(`/triggers/${trigger.id}/actions`, { ...draft, position: index });
  }

  for (const surplus of existing.slice(drafts.length)) {
    await api.delete(`/triggers/${trigger.id}/actions/${surplus.id}`);
  }
}
