'use client';

import { useEffect, useMemo, useState } from 'react';
import Link from 'next/link';
import { useRouter, useSearchParams } from 'next/navigation';
import { ApiError, api } from '@/lib/api';
import {
  TriggerBuilder,
  emptyDraft,
  type TriggerDraft,
} from '@/components/trigger-builder';
import { Alert, Button, Spinner } from '@/components/ui';
import type {
  ActionDescriptor,
  CameraSource,
  PresetDescriptor,
  Trigger,
} from '@/lib/types';

export default function NewTriggerPage() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const presetSourceId = searchParams.get('sourceId') ?? '';

  const [draft, setDraft] = useState<TriggerDraft>(() => emptyDraft(presetSourceId));
  const [presets, setPresets] = useState<PresetDescriptor[]>([]);
  const [actions, setActions] = useState<ActionDescriptor[]>([]);
  const [sources, setSources] = useState<CameraSource[]>([]);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({});

  useEffect(() => {
    (async () => {
      try {
        const [catalog, sourceList] = await Promise.all([
          api.get<{ presets: PresetDescriptor[]; actions: ActionDescriptor[] }>(
            '/catalog',
          ),
          api.get<{ items: CameraSource[] }>('/sources'),
        ]);
        setPresets(catalog.presets);
        setActions(catalog.actions);
        setSources(sourceList.items);
      } catch (exception) {
        setError(
          exception instanceof Error ? exception.message : 'Could not load the builder.',
        );
      } finally {
        setLoading(false);
      }
    })();
  }, []);

  const preset = useMemo(
    () => presets.find((p) => p.id === draft.presetId),
    [presets, draft.presetId],
  );

  // Client-side readiness check, purely to keep the button honest. The API validates
  // everything again and is the real gate.
  const blocker = useMemo(() => {
    if (!draft.sourceId) return 'Choose a camera.';
    if (!draft.name.trim()) return 'Name the trigger.';
    if (!draft.presetId) return 'Choose what to detect.';
    if (preset?.zoneRequirement === 'REQUIRED' && draft.zoneIds.length === 0) {
      return 'This detection type needs at least one zone.';
    }
    if (draft.actions.length === 0) return 'Add at least one trigger action.';
    return null;
  }, [draft, preset]);

  const save = async () => {
    setSaving(true);
    setError(null);
    setFieldErrors({});

    try {
      // Two phases because actions are a sub-resource of the created trigger.
      const created = await api.post<Trigger>('/triggers', {
        sourceId: draft.sourceId,
        name: draft.name.trim(),
        presetId: draft.presetId,
        contextPrompt: draft.contextPrompt.trim() || null,
        config: draft.config,
        confidenceThreshold: draft.confidenceThreshold,
        cooldownSeconds: draft.cooldownSeconds,
        schedule: draft.schedule,
        zoneIds: draft.zoneIds,
        enabled: draft.enabled,
      });

      // Sequential, not parallel: `position` defaults to the current action count, so
      // concurrent creates would race and produce duplicate positions — which decides
      // escalation order.
      for (const action of draft.actions) {
        await api.post(`/triggers/${created.id}/actions`, action);
      }

      router.push(`/triggers/${created.id}`);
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
      setSaving(false);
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
    <div className="mx-auto max-w-3xl space-y-6">
      <div>
        <Link href="/triggers" className="text-sm text-slate-500 hover:text-slate-700">
          ← Triggers
        </Link>
        <h1 className="mt-2 text-xl font-semibold text-slate-900">New trigger</h1>
      </div>

      {error && <Alert tone="danger">{error}</Alert>}

      {sources.length === 0 ? (
        <Alert tone="warning">
          Add a camera first —{' '}
          <Link href="/cameras" className="font-medium underline underline-offset-2">
            go to cameras
          </Link>
          .
        </Alert>
      ) : (
        <>
          <TriggerBuilder
            draft={draft}
            onChange={setDraft}
            presets={presets}
            actions={actions}
            sources={sources}
            fieldErrors={fieldErrors}
          />

          <div className="sticky bottom-4 flex items-center justify-between gap-4 rounded-xl border border-slate-200 bg-white px-5 py-3.5 shadow-lg">
            <p className="text-sm text-slate-500">
              {blocker ?? 'Ready to save.'}
            </p>
            <div className="flex gap-2">
              <Link href="/triggers">
                <Button variant="secondary" disabled={saving}>
                  Cancel
                </Button>
              </Link>
              <Button onClick={save} loading={saving} disabled={Boolean(blocker)}>
                Create trigger
              </Button>
            </div>
          </div>
        </>
      )}
    </div>
  );
}
