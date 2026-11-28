'use client';

import { useEffect, useMemo, useState } from 'react';
import {
  Alert,
  Badge,
  Button,
  Card,
  CardHeader,
  Field,
  Input,
  Select,
  Textarea,
  TierBadge,
  Toggle,
} from './ui';
import { SchemaForm } from './schema-form';
import { api } from '@/lib/api';
import { useFlag } from '@/lib/flags';
import { formatDuration } from '@/lib/format';
import type {
  ActionDescriptor,
  ActionTypeId,
  CameraSource,
  Device,
  JsonSchema,
  Page,
  PresetDescriptor,
  Schedule,
  Trigger,
} from '@/lib/types';

/** A pending action, before it has been persisted. */
export interface DraftAction {
  type: ActionTypeId;
  config: Record<string, unknown>;
  includeThumbnail: boolean;
  includeClip: boolean;
  escalateAfterSeconds: number | null;
}

export interface TriggerDraft {
  name: string;
  sourceId: string;
  presetId: string;
  contextPrompt: string;
  config: Record<string, unknown>;
  confidenceThreshold: number;
  cooldownSeconds: number;
  schedule: Schedule | null;
  zoneIds: string[];
  enabled: boolean;
  actions: DraftAction[];
}

export function emptyDraft(sourceId = ''): TriggerDraft {
  return {
    name: '',
    sourceId,
    presetId: '',
    contextPrompt: '',
    config: {},
    confidenceThreshold: 0.6,
    cooldownSeconds: 180,
    schedule: null,
    zoneIds: [],
    enabled: true,
    actions: [],
  };
}

export function draftFromTrigger(trigger: Trigger): TriggerDraft {
  return {
    name: trigger.name,
    sourceId: trigger.sourceId,
    presetId: trigger.presetId,
    contextPrompt: trigger.contextPrompt ?? '',
    config: trigger.config,
    confidenceThreshold: trigger.confidenceThreshold,
    cooldownSeconds: trigger.cooldownSeconds,
    schedule: trigger.schedule,
    zoneIds: trigger.zones.map((z) => z.id),
    enabled: trigger.enabled,
    actions: trigger.actions.map((a) => ({
      type: a.type,
      config: a.config,
      includeThumbnail: a.includeThumbnail,
      includeClip: a.includeClip,
      escalateAfterSeconds: a.escalateAfterSeconds,
    })),
  };
}

export function TriggerBuilder({
  draft,
  onChange,
  presets,
  actions: actionCatalog,
  sources,
  fieldErrors,
  /** Preset cannot change after creation — it would invalidate config and dwell state. */
  lockPreset,
}: {
  draft: TriggerDraft;
  onChange: (draft: TriggerDraft) => void;
  presets: PresetDescriptor[];
  actions: ActionDescriptor[];
  sources: CameraSource[];
  fieldErrors?: Record<string, string>;
  lockPreset?: boolean;
}) {
  const preset = useMemo(
    () => presets.find((p) => p.id === draft.presetId),
    [presets, draft.presetId],
  );
  const source = useMemo(
    () => sources.find((s) => s.id === draft.sourceId),
    [sources, draft.sourceId],
  );

  const zones = source?.zones ?? [];
  const patch = (changes: Partial<TriggerDraft>) => onChange({ ...draft, ...changes });

  const selectPreset = (presetId: string) => {
    const chosen = presets.find((p) => p.id === presetId);
    if (!chosen) {
      patch({ presetId });
      return;
    }
    // Adopt the preset's own recommendations. A fall detector and an intrusion rule want
    // very different thresholds, so inheriting a global default would be wrong for both.
    patch({
      presetId,
      config: { ...chosen.defaultConfig },
      confidenceThreshold: chosen.defaultConfidenceThreshold,
      cooldownSeconds: chosen.defaultCooldownSeconds,
      contextPrompt: chosen.supportsContext ? draft.contextPrompt : '',
      zoneIds: chosen.zoneRequirement === 'UNUSED' ? [] : draft.zoneIds,
    });
  };

  return (
    <div className="space-y-6">
      {/* ---------------- 1. Camera ---------------- */}
      <Card>
        <CardHeader
          title="1. Camera"
          description="Which feed should this rule watch?"
        />
        <div className="space-y-4 px-5 py-4">
          <Field label="Camera" required error={fieldErrors?.sourceId}>
            <Select
              value={draft.sourceId}
              onChange={(event) =>
                patch({ sourceId: event.target.value, zoneIds: [] })
              }
            >
              <option value="">Select a camera…</option>
              {sources.map((s) => (
                <option key={s.id} value={s.id}>
                  {s.name}
                  {s.location ? ` — ${s.location}` : ''}
                </option>
              ))}
            </Select>
          </Field>

          <Field label="Rule name" required error={fieldErrors?.name}>
            <Input
              value={draft.name}
              placeholder="After-hours driveway intrusion"
              onChange={(event) => patch({ name: event.target.value })}
            />
          </Field>
        </div>
      </Card>

      {/* ---------------- 2. What to detect ---------------- */}
      <Card>
        <CardHeader
          title="2. What to detect"
          description="Pick a monitoring activity, then narrow it with your own context."
        />
        <div className="space-y-5 px-5 py-4">
          {lockPreset ? (
            <div className="rounded-md bg-slate-50 px-3.5 py-2.5">
              <p className="text-sm font-medium text-slate-800">{preset?.label}</p>
              <p className="mt-0.5 text-xs text-slate-500">
                The detection type cannot be changed after creation. Create a new rule
                instead.
              </p>
            </div>
          ) : (
            <PresetPicker
              presets={presets}
              selected={draft.presetId}
              onSelect={selectPreset}
            />
          )}
          {fieldErrors?.presetId && (
            <Alert tone="danger">{fieldErrors.presetId}</Alert>
          )}

          {preset && (
            <>
              {/* The "Add Context" box from the brief. */}
              {preset.supportsContext && (
                <Field
                  label="Add Context"
                  hint="Optional. Describe in plain language what matters, or what to ignore. VisionPilot AI applies this to every detection before alerting you."
                  error={fieldErrors?.contextPrompt}
                >
                  <Textarea
                    value={draft.contextPrompt}
                    maxLength={2000}
                    placeholder="Ignore delivery couriers who stay on the paved path and leave within a minute."
                    onChange={(event) => patch({ contextPrompt: event.target.value })}
                  />
                </Field>
              )}

              {preset.zoneRequirement !== 'UNUSED' && (
                <ZoneSelector
                  zones={zones}
                  selected={draft.zoneIds}
                  required={preset.zoneRequirement === 'REQUIRED'}
                  sourceId={draft.sourceId}
                  error={fieldErrors?.zoneIds}
                  onChange={(zoneIds) => patch({ zoneIds })}
                />
              )}

              <div className="border-t border-slate-200 pt-4">
                <p className="mb-3 text-sm font-medium text-slate-800">
                  Detection settings
                </p>
                <SchemaForm
                  schema={preset.configJsonSchema}
                  values={draft.config}
                  errors={fieldErrors}
                  onChange={(config) => patch({ config })}
                />
              </div>
            </>
          )}
        </div>
      </Card>

      {/* ---------------- 3. Sensitivity ---------------- */}
      {preset && (
        <Card>
          <CardHeader
            title="3. Sensitivity and timing"
            description="Controls how certain VisionPilot must be, and how often it may alert."
          />
          <div className="space-y-5 px-5 py-4">
            <div>
              <div className="mb-1.5 flex items-baseline justify-between">
                <span className="text-sm font-medium text-slate-800">
                  Confidence threshold
                </span>
                <span className="text-sm tabular-nums text-slate-600">
                  {Math.round(draft.confidenceThreshold * 100)}%
                </span>
              </div>
              <input
                type="range"
                min={0.1}
                max={0.95}
                step={0.05}
                value={draft.confidenceThreshold}
                onChange={(event) =>
                  patch({ confidenceThreshold: Number(event.target.value) })
                }
                className="w-full accent-blue-600"
              />
              <p className="mt-1 text-xs text-slate-500">
                Lower catches more but raises false alarms. Higher is quieter but can miss
                events.
                {preset.category === 'SAFETY' &&
                  ' For safety rules a lower value is usually right — a missed incident costs more than an extra alert.'}
              </p>
            </div>

            <Field
              label="Cooldown"
              hint={`After an alert, stay quiet for this long. Currently ${formatDuration(
                draft.cooldownSeconds,
              )}. Without a cooldown, one person lingering generates hundreds of messages.`}
              error={fieldErrors?.cooldownSeconds}
            >
              <Input
                type="number"
                min={0}
                max={86400}
                value={draft.cooldownSeconds}
                onChange={(event) =>
                  patch({ cooldownSeconds: Number(event.target.value) })
                }
              />
            </Field>

            <ScheduleEditor
              schedule={draft.schedule}
              timezone={source?.timezone}
              onChange={(schedule) => patch({ schedule })}
            />
          </div>
        </Card>
      )}

      {/* ---------------- 4. Trigger actions ---------------- */}
      {preset && (
        <Card>
          <CardHeader
            title="4. Trigger actions"
            description="What should happen the moment this rule matches?"
          />
          <div className="px-5 py-4">
            <ActionEditor
              actions={draft.actions}
              catalog={actionCatalog}
              onChange={(actions) => patch({ actions })}
            />
          </div>
        </Card>
      )}
    </div>
  );
}

// ---------------- preset picker ----------------

const CATEGORY_LABELS: Record<string, string> = {
  INTRUSION: 'Security & intrusion',
  SAFETY: 'Safety',
  OPERATIONS: 'Operations',
  ASSET: 'Asset protection',
};

function PresetPicker({
  presets,
  selected,
  onSelect,
}: {
  presets: PresetDescriptor[];
  selected: string;
  onSelect: (presetId: string) => void;
}) {
  const grouped = useMemo(() => {
    const map = new Map<string, PresetDescriptor[]>();
    for (const preset of presets) {
      const list = map.get(preset.category) ?? [];
      list.push(preset);
      map.set(preset.category, list);
    }
    return [...map.entries()];
  }, [presets]);

  return (
    <div className="space-y-5">
      {grouped.map(([category, items]) => (
        <div key={category}>
          <p className="mb-2 text-xs font-semibold tracking-wide text-slate-500 uppercase">
            {CATEGORY_LABELS[category] ?? category}
          </p>
          <div className="grid gap-2.5 sm:grid-cols-2">
            {items.map((preset) => {
              const active = preset.id === selected;
              return (
                <button
                  key={preset.id}
                  type="button"
                  onClick={() => onSelect(preset.id)}
                  className={`rounded-lg border p-3.5 text-left transition-colors ${
                    active
                      ? 'border-blue-500 bg-blue-50 ring-1 ring-blue-500'
                      : 'border-slate-200 hover:border-slate-300 hover:bg-slate-50'
                  }`}
                >
                  <div className="flex items-start justify-between gap-2">
                    <span className="text-sm font-medium text-slate-900">
                      {preset.label}
                    </span>
                    {preset.zoneRequirement === 'REQUIRED' && (
                      <Badge tone="info">zone required</Badge>
                    )}
                  </div>
                  <p className="mt-1 text-xs leading-relaxed text-slate-600">
                    {preset.description}
                  </p>
                </button>
              );
            })}
          </div>
        </div>
      ))}
    </div>
  );
}

// ---------------- zone selector ----------------

function ZoneSelector({
  zones,
  selected,
  required,
  sourceId,
  error,
  onChange,
}: {
  zones: { id: string; name: string; color: string }[];
  selected: string[];
  required: boolean;
  sourceId: string;
  error?: string;
  onChange: (zoneIds: string[]) => void;
}) {
  if (!sourceId) {
    return (
      <Alert tone="info">Select a camera first to choose its zones.</Alert>
    );
  }

  if (zones.length === 0) {
    return (
      <Alert tone={required ? 'warning' : 'info'}>
        This camera has no zones yet.{' '}
        {required
          ? 'This detection type needs at least one — draw one on the camera page first.'
          : 'Without a zone the whole frame is monitored, which is noisier.'}{' '}
        <a
          href={`/cameras/${sourceId}`}
          className="font-medium underline underline-offset-2"
        >
          Manage zones
        </a>
      </Alert>
    );
  }

  return (
    <Field
      label="Zones"
      required={required}
      error={error}
      hint={
        required
          ? undefined
          : 'Leave all unselected to monitor the entire camera view.'
      }
    >
      <div className="flex flex-wrap gap-2">
        {zones.map((zone) => {
          const active = selected.includes(zone.id);
          return (
            <button
              key={zone.id}
              type="button"
              onClick={() =>
                onChange(
                  active
                    ? selected.filter((id) => id !== zone.id)
                    : [...selected, zone.id],
                )
              }
              className={`inline-flex items-center gap-2 rounded-full border px-3 py-1.5 text-sm transition-colors ${
                active
                  ? 'border-blue-500 bg-blue-50 text-blue-900'
                  : 'border-slate-300 text-slate-700 hover:bg-slate-50'
              }`}
            >
              <span
                className="size-2.5 rounded-sm"
                style={{ backgroundColor: zone.color }}
              />
              {zone.name}
            </button>
          );
        })}
      </div>
    </Field>
  );
}

// ---------------- schedule ----------------

const DAY_LABELS = [
  { value: 1, label: 'Mon' },
  { value: 2, label: 'Tue' },
  { value: 3, label: 'Wed' },
  { value: 4, label: 'Thu' },
  { value: 5, label: 'Fri' },
  { value: 6, label: 'Sat' },
  { value: 7, label: 'Sun' },
];

function ScheduleEditor({
  schedule,
  timezone,
  onChange,
}: {
  schedule: Schedule | null;
  timezone?: string;
  onChange: (schedule: Schedule | null) => void;
}) {
  const enabled = schedule !== null;
  const range = schedule?.ranges?.[0] ?? { from: '19:00', to: '06:00' };
  const days = schedule?.days ?? [];

  const wrapsMidnight = range.from > range.to;

  return (
    <div className="border-t border-slate-200 pt-4">
      <div className="flex items-start justify-between gap-4">
        <div>
          <p className="text-sm font-medium text-slate-800">Only alert during hours</p>
          <p className="mt-0.5 text-xs text-slate-500">
            Off means always active. A schedule is the cheapest way to cut false alarms —
            out-of-hours rules cost nothing to evaluate.
          </p>
        </div>
        <Toggle
          label="Restrict to a schedule"
          checked={enabled}
          onChange={(value) =>
            onChange(
              value
                ? { tz: timezone, days: [], ranges: [{ from: '19:00', to: '06:00' }] }
                : null,
            )
          }
        />
      </div>

      {enabled && (
        <div className="mt-4 space-y-4 rounded-lg bg-slate-50 p-4">
          <div className="grid grid-cols-2 gap-3">
            <Field label="From">
              <Input
                type="time"
                value={range.from}
                onChange={(event) =>
                  onChange({
                    ...schedule,
                    ranges: [{ from: event.target.value, to: range.to }],
                  })
                }
              />
            </Field>
            <Field label="To">
              <Input
                type="time"
                value={range.to}
                onChange={(event) =>
                  onChange({
                    ...schedule,
                    ranges: [{ from: range.from, to: event.target.value }],
                  })
                }
              />
            </Field>
          </div>

          {wrapsMidnight && (
            <p className="text-xs text-slate-600">
              This window crosses midnight, so it runs overnight. Days below refer to the
              evening the window opens.
            </p>
          )}

          <div>
            <p className="mb-2 text-sm font-medium text-slate-800">
              Days{' '}
              <span className="font-normal text-slate-500">
                (none selected = every day)
              </span>
            </p>
            <div className="flex flex-wrap gap-1.5">
              {DAY_LABELS.map((day) => {
                const active = days.includes(day.value);
                return (
                  <button
                    key={day.value}
                    type="button"
                    onClick={() =>
                      onChange({
                        ...schedule,
                        days: active
                          ? days.filter((d) => d !== day.value)
                          : [...days, day.value].sort(),
                      })
                    }
                    className={`rounded-md border px-2.5 py-1 text-xs font-medium ${
                      active
                        ? 'border-blue-500 bg-blue-600 text-white'
                        : 'border-slate-300 bg-white text-slate-700 hover:bg-slate-100'
                    }`}
                  >
                    {day.label}
                  </button>
                );
              })}
            </div>
          </div>

          {timezone && (
            <p className="text-xs text-slate-500">Times are in {timezone}.</p>
          )}
        </div>
      )}
    </div>
  );
}

// ---------------- actions ----------------

function ActionEditor({
  actions,
  catalog,
  onChange,
}: {
  actions: DraftAction[];
  catalog: ActionDescriptor[];
  onChange: (actions: DraftAction[]) => void;
}) {
  const [adding, setAdding] = useState(false);
  // Relay actions ship dark: an admin turns them on with the feature flag.
  const relayFlag = useFlag('feature.relay_actions').enabled;
  const webhookFlag = useFlag('feature.webhooks').enabled;
  const pushFlag = useFlag('feature.push').enabled;
  const voiceFlag = useFlag('feature.voice').enabled;
  const gated: Partial<Record<string, boolean>> = {
    RELAY: relayFlag,
    WEBHOOK: webhookFlag,
    PUSH: pushFlag,
    VOICE: voiceFlag,
  };
  const available = catalog.filter((a) => a.available && gated[a.type] !== false);
  const planned = catalog.filter((a) => !a.available);

  const add = (descriptor: ActionDescriptor) => {
    onChange([
      ...actions,
      {
        type: descriptor.type,
        config: { ...descriptor.defaultConfig },
        includeThumbnail: descriptor.supportsThumbnail,
        includeClip: false,
        escalateAfterSeconds: null,
      },
    ]);
    setAdding(false);
  };

  return (
    <div className="space-y-4">
      {actions.length === 0 && !adding && (
        <Alert tone="warning">
          This rule has no actions, so a match would be recorded but nobody would be told.
          Add at least one.
        </Alert>
      )}

      {actions.map((action, index) => {
        const descriptor = catalog.find((a) => a.type === action.type);
        if (!descriptor) return null;

        return (
          <div
            key={`${action.type}-${index}`}
            className="rounded-lg border border-slate-200"
          >
            <div className="flex items-center justify-between gap-3 border-b border-slate-200 bg-slate-50 px-4 py-2.5">
              <div className="flex items-center gap-2.5">
                <span className="text-xs font-medium text-slate-400 tabular-nums">
                  {index + 1}
                </span>
                <span className="text-sm font-medium text-slate-900">
                  {descriptor.label}
                </span>
                <TierBadge tier={descriptor.tier} />
              </div>
              <div className="flex items-center gap-1">
                {index > 0 && (
                  <Button
                    variant="ghost"
                    onClick={() => {
                      const next = [...actions];
                      [next[index - 1], next[index]] = [next[index]!, next[index - 1]!];
                      onChange(next);
                    }}
                    aria-label="Move up"
                  >
                    ↑
                  </Button>
                )}
                <Button
                  variant="ghost"
                  className="text-red-600 hover:bg-red-50"
                  onClick={() => onChange(actions.filter((_, i) => i !== index))}
                >
                  Remove
                </Button>
              </div>
            </div>

            <div className="space-y-4 px-4 py-4">
              {descriptor.tier === 'HIGH_CONSEQUENCE' && (
                <Alert tone="warning">
                  This action needs a person to confirm it in the app before it runs, and
                  the confirmation is recorded in the audit log.
                </Alert>
              )}

              {action.type === 'RELAY' && (
                <RelayDevicePicker
                  value={String(action.config.deviceId ?? '')}
                  onChange={(deviceId) => {
                    const next = [...actions];
                    next[index] = { ...action, config: { ...action.config, deviceId } };
                    onChange(next);
                  }}
                />
              )}

              <SchemaForm
                schema={
                  action.type === 'RELAY'
                    ? withoutProperty(descriptor.configJsonSchema, 'deviceId')
                    : descriptor.configJsonSchema
                }
                values={action.config}
                onChange={(config) => {
                  const next = [...actions];
                  next[index] = { ...action, config };
                  onChange(next);
                }}
              />

              <div className="grid gap-3 border-t border-slate-100 pt-3 sm:grid-cols-2">
                {descriptor.supportsThumbnail && (
                  <label className="flex items-center gap-2.5 text-sm text-slate-700">
                    <input
                      type="checkbox"
                      checked={action.includeThumbnail}
                      onChange={(event) => {
                        const next = [...actions];
                        next[index] = {
                          ...action,
                          includeThumbnail: event.target.checked,
                        };
                        onChange(next);
                      }}
                      className="rounded border-slate-300 accent-blue-600"
                    />
                    Attach a snapshot
                  </label>
                )}
                {descriptor.supportsClip && (
                  <label className="flex items-center gap-2.5 text-sm text-slate-700">
                    <input
                      type="checkbox"
                      checked={action.includeClip}
                      onChange={(event) => {
                        const next = [...actions];
                        next[index] = { ...action, includeClip: event.target.checked };
                        onChange(next);
                      }}
                      className="rounded border-slate-300 accent-blue-600"
                    />
                    Attach a 10-second clip
                  </label>
                )}
              </div>

              {index < actions.length - 1 && (
                <Field
                  label="Escalate if nobody acknowledges"
                  hint="Seconds to wait before running the next action. Leave blank to never escalate."
                >
                  <Input
                    type="number"
                    min={10}
                    max={3600}
                    value={action.escalateAfterSeconds ?? ''}
                    placeholder="e.g. 120"
                    onChange={(event) => {
                      const next = [...actions];
                      next[index] = {
                        ...action,
                        escalateAfterSeconds: event.target.value
                          ? Number(event.target.value)
                          : null,
                      };
                      onChange(next);
                    }}
                  />
                </Field>
              )}
            </div>
          </div>
        );
      })}

      {adding ? (
        <div className="rounded-lg border border-blue-200 bg-blue-50 p-4">
          <p className="mb-3 text-sm font-medium text-blue-900">Choose an action</p>
          <div className="grid gap-2 sm:grid-cols-2">
            {available.map((descriptor) => (
              <button
                key={descriptor.type}
                type="button"
                onClick={() => add(descriptor)}
                className="rounded-lg border border-slate-200 bg-white p-3 text-left hover:border-slate-300"
              >
                <div className="flex items-center gap-2">
                  <span className="text-sm font-medium text-slate-900">
                    {descriptor.label}
                  </span>
                  <TierBadge tier={descriptor.tier} />
                </div>
                <p className="mt-1 text-xs text-slate-600">{descriptor.description}</p>
              </button>
            ))}
          </div>

          {planned.length > 0 && (
            <div className="mt-4 border-t border-blue-200 pt-3">
              <p className="mb-2 text-xs font-semibold tracking-wide text-blue-900 uppercase">
                Coming soon
              </p>
              <ul className="space-y-1.5">
                {planned.map((descriptor) => (
                  <li key={descriptor.type} className="text-xs text-slate-600">
                    <span className="font-medium text-slate-700">
                      {descriptor.label}
                    </span>{' '}
                    — {descriptor.description}
                  </li>
                ))}
              </ul>
            </div>
          )}

          <Button variant="ghost" className="mt-3" onClick={() => setAdding(false)}>
            Cancel
          </Button>
        </div>
      ) : (
        <Button variant="secondary" onClick={() => setAdding(true)}>
          + Add trigger action
        </Button>
      )}
    </div>
  );
}

function withoutProperty(schema: JsonSchema, key: string): JsonSchema {
  const { [key]: _removed, ...rest } = schema.properties ?? {};
  void _removed;
  return { ...schema, properties: rest, required: schema.required?.filter((k) => k !== key) };
}

/**
 * Device chooser for the RELAY action. The schema form would show a free-text id, which is
 * easy to get wrong. The API still validates that the device belongs to the organisation.
 */
function RelayDevicePicker({
  value,
  onChange,
}: {
  value: string;
  onChange: (deviceId: string) => void;
}) {
  const [devices, setDevices] = useState<Device[] | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let cancelled = false;
    api
      .get<Page<Device>>('/devices?limit=100')
      .then((page) => {
        if (!cancelled) setDevices(page.items.filter((d) => d.status !== 'REVOKED'));
      })
      .catch(() => {
        if (!cancelled) setFailed(true);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  if (failed) {
    return <Alert tone="warning">Could not load devices. Is the device platform enabled?</Alert>;
  }
  const chosen = devices?.find((d) => d.id === value);
  return (
    <div className="space-y-2">
      <Field label="Device" required>
        <Select value={value} onChange={(event) => onChange(event.target.value)}>
          <option value="">{devices ? 'Choose a device' : 'Loading...'}</option>
          {devices?.map((d) => (
            <option key={d.id} value={d.id}>
              {d.name} ({d.kind.toLowerCase().replace(/_/g, ' ')})
            </option>
          ))}
        </Select>
      </Field>
      {chosen && !chosen.failSafeConfigured && (
        <Alert tone="warning">
          This device has no fail-safe state yet, so the action will be refused.
        </Alert>
      )}
      {chosen?.trustTier === 'third_party' && (
        <Alert tone="warning">
          Third-party device: lower trust and no signed acknowledgement.
        </Alert>
      )}
    </div>
  );
}
