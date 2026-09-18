'use client';

import { useCallback, useEffect, useState } from 'react';
import { api } from '@/lib/api';
import { useAuth } from '@/lib/auth-context';
import {
  Alert,
  Badge,
  Button,
  Card,
  CardHeader,
  Spinner,
  Toggle,
} from '@/components/ui';
import type { ModelBinding, ResolvedBinding } from '@/lib/types';

/**
 * Platform-admin model routing.
 *
 * This is the only surface in the product where model names appear. Everything a tenant
 * sees says "VisionPilot AI" — the indirection is what makes that true structurally
 * rather than by convention, and it is also how a fine-tuned checkpoint gets promoted
 * without a deploy.
 */
export default function ModelBindingsPage() {
  const { isPlatformAdmin } = useAuth();
  const [resolved, setResolved] = useState<ResolvedBinding[]>([]);
  const [bindings, setBindings] = useState<ModelBinding[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      const [resolvedData, bindingData] = await Promise.all([
        api.get<ResolvedBinding[]>('/admin/model-bindings/resolved'),
        api.get<ModelBinding[]>('/admin/model-bindings'),
      ]);
      setResolved(resolvedData);
      setBindings(bindingData);
      setError(null);
    } catch (exception) {
      setError(
        exception instanceof Error ? exception.message : 'Could not load model bindings.',
      );
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const toggleActive = async (binding: ModelBinding, isActive: boolean) => {
    try {
      await api.patch(`/admin/model-bindings/${binding.id}`, { isActive });
      await load();
    } catch (exception) {
      setError(
        exception instanceof Error ? exception.message : 'Could not update the binding.',
      );
    }
  };

  if (!isPlatformAdmin) {
    return <Alert tone="danger">Platform administrator access required.</Alert>;
  }

  if (loading) {
    return (
      <div className="grid place-items-center py-24">
        <Spinner className="size-8 text-slate-400" />
      </div>
    );
  }

  const unbound = resolved.filter((entry) => !entry.healthy);

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-xl font-semibold text-slate-900">AI models</h1>
        <p className="mt-1 text-sm text-slate-500">
          Which model serves each detection type. Never shown to tenants — they only see
          &ldquo;VisionPilot AI&rdquo;.
        </p>
      </div>

      {error && <Alert tone="danger">{error}</Alert>}

      {unbound.length > 0 && (
        <Alert tone="danger">
          <strong>
            {unbound.length} preset{unbound.length > 1 ? 's' : ''} cannot run.
          </strong>{' '}
          No active binding for: {unbound.map((e) => e.presetLabel).join(', ')}. Triggers
          using them will silently produce no events until a binding is activated.
        </Alert>
      )}

      <Card>
        <CardHeader
          title="Effective routing"
          description="What each preset resolves to right now, after preset-specific overrides."
        />
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead className="border-b border-slate-200 bg-slate-50 text-left text-xs tracking-wide text-slate-500 uppercase">
              <tr>
                <th className="px-5 py-2.5 font-medium">Detection type</th>
                <th className="px-5 py-2.5 font-medium">Capability</th>
                <th className="px-5 py-2.5 font-medium">Model</th>
                <th className="px-5 py-2.5 font-medium">Source</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {resolved.map((entry) => (
                <tr key={`${entry.presetId}-${entry.capability}`}>
                  <td className="px-5 py-3 text-slate-900">{entry.presetLabel}</td>
                  <td className="px-5 py-3 text-slate-600">
                    {entry.capability.replace(/_/g, ' ').toLowerCase()}
                  </td>
                  <td className="px-5 py-3">
                    {entry.modelRef ? (
                      <span className="font-mono text-xs text-slate-700">
                        {entry.modelRef}
                        {entry.version !== null && (
                          <span className="ml-1.5 text-slate-400">v{entry.version}</span>
                        )}
                      </span>
                    ) : (
                      <Badge tone="danger">unbound</Badge>
                    )}
                  </td>
                  <td className="px-5 py-3">
                    {entry.source === 'PRESET_OVERRIDE' ? (
                      <Badge tone="info">override</Badge>
                    ) : entry.source === 'DEFAULT' ? (
                      <Badge tone="neutral">default</Badge>
                    ) : (
                      <Badge tone="danger">none</Badge>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </Card>

      <Card>
        <CardHeader
          title="All bindings"
          description="Only one version per scope may be active. Activating a new version deactivates its siblings."
        />
        <ul className="divide-y divide-slate-100">
          {bindings.map((binding) => (
            <li
              key={binding.id}
              className="flex flex-wrap items-center justify-between gap-4 px-5 py-3.5"
            >
              <div className="min-w-0">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="font-mono text-xs text-slate-800">
                    {binding.modelRef}
                  </span>
                  <Badge tone="neutral">v{binding.version}</Badge>
                  {binding.isActive ? (
                    <Badge tone="success">active</Badge>
                  ) : (
                    <Badge tone="neutral">staged</Badge>
                  )}
                  {binding.scope === 'PRESET' && (
                    <Badge tone="info">{binding.presetLabel}</Badge>
                  )}
                </div>
                <p className="mt-1 text-xs text-slate-500">
                  {binding.capability.replace(/_/g, ' ').toLowerCase()} ·{' '}
                  {binding.provider.replace(/_/g, ' ').toLowerCase()} ·{' '}
                  {binding._count.events} event
                  {binding._count.events === 1 ? '' : 's'} attributed
                </p>
                {binding.notes && (
                  <p className="mt-1 text-xs text-slate-600 italic">{binding.notes}</p>
                )}
              </div>

              <Toggle
                label={`Activate ${binding.modelRef} v${binding.version}`}
                checked={binding.isActive}
                onChange={(value) => toggleActive(binding, value)}
              />
            </li>
          ))}
        </ul>
      </Card>

      <Alert tone="info">
        Bindings are created through the API (<code>POST /api/admin/model-bindings</code>)
        so a new checkpoint can be staged inactive, verified, then activated. A binding
        that has produced events cannot be deleted — that provenance is what makes a
        quality comparison or a rollback possible.
      </Alert>
    </div>
  );
}
