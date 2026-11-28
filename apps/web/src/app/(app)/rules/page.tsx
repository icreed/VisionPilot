'use client';

import { useCallback, useEffect, useState } from 'react';
import { api } from '@/lib/api';
import { useAuth } from '@/lib/auth-context';
import { formatRelative } from '@/lib/format';
import { FlagGate } from '@/components/flag-gate';
import {
  Alert,
  Badge,
  Button,
  Card,
  EmptyState,
  Field,
  Input,
  Modal,
  Select,
  Spinner,
  Toggle,
} from '@/components/ui';
import {
  ARMING_MODES,
  type ArmingMode,
  type ArmingState,
  type Page,
  type Rule,
  type RuleSchedule,
  type RuleValidation,
  type Trigger,
} from '@/lib/types';

const PAGE_SIZE = 25;
const WEEKDAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];

export default function RulesPage() {
  return (
    <FlagGate
      flag="feature.rules_engine"
      loadingFallback={
        <div className="grid place-items-center py-24">
          <Spinner className="size-8 text-slate-400" />
        </div>
      }
      fallback={<Alert tone="warning">Rules are not enabled for this account.</Alert>}
    >
      <RulesView />
    </FlagGate>
  );
}

function errorText(exception: unknown, fallback: string): string {
  return exception instanceof Error ? exception.message : fallback;
}

function ArmingControl() {
  const { canManage } = useAuth();
  const [state, setState] = useState<ArmingState | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    api
      .get<ArmingState>('/arming')
      .then(setState)
      .catch((e) => setError(errorText(e, 'Could not load the arming mode.')));
  }, []);

  const choose = async (mode: ArmingMode) => {
    setBusy(true);
    setError(null);
    try {
      setState(await api.put<ArmingState>('/arming', { mode }));
    } catch (e) {
      setError(errorText(e, 'Could not change the arming mode.'));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Card>
      <div className="space-y-3 px-4 py-4 sm:px-5">
        <div>
          <h2 className="text-sm font-semibold text-slate-900">Arming mode</h2>
          {state && (
            <p className="mt-0.5 text-xs text-slate-500">
              Changed {formatRelative(state.changedAt)} by {state.changedBySource.toLowerCase()}.
            </p>
          )}
        </div>
        {error && <Alert tone="danger">{error}</Alert>}
        <div className="flex flex-wrap gap-2">
          {ARMING_MODES.map((mode) => (
            <Button
              key={mode}
              variant={state?.mode === mode ? 'primary' : 'secondary'}
              disabled={!canManage || busy || state === null}
              onClick={() => void choose(mode)}
            >
              {mode.toLowerCase()}
            </Button>
          ))}
        </div>
        {!canManage && (
          <p className="text-xs text-slate-500">Only admins and owners can change the mode.</p>
        )}
      </div>
    </Card>
  );
}

interface Draft {
  id: string | null;
  name: string;
  expression: string;
  enabled: boolean;
  triggerId: string;
  actionTriggerId: string;
  modes: ArmingMode[];
  useSchedule: boolean;
  tz: string;
  days: number[];
  ranges: { from: string; to: string }[];
  confidenceBoost: string;
  cooldownSeconds: string;
}

function emptyDraft(): Draft {
  return {
    id: null,
    name: '',
    expression: '',
    enabled: true,
    triggerId: '',
    actionTriggerId: '',
    modes: [...ARMING_MODES],
    useSchedule: false,
    tz: '',
    days: [],
    ranges: [],
    confidenceBoost: '0',
    cooldownSeconds: '60',
  };
}

function draftFrom(rule: Rule): Draft {
  return {
    id: rule.id,
    name: rule.name,
    expression: rule.expression,
    enabled: rule.enabled,
    triggerId: rule.triggerId ?? '',
    actionTriggerId: rule.actionTriggerId ?? '',
    modes: rule.modes,
    useSchedule: rule.schedule !== null,
    tz: rule.schedule?.tz ?? '',
    days: rule.schedule?.days ?? [],
    ranges: rule.schedule?.ranges ?? [],
    confidenceBoost: String(rule.confidenceBoost),
    cooldownSeconds: String(rule.cooldownSeconds),
  };
}

function scheduleOf(draft: Draft): RuleSchedule | null {
  if (!draft.useSchedule) return null;
  return {
    tz: draft.tz.trim() === '' ? null : draft.tz.trim(),
    days: draft.days,
    ranges: draft.ranges,
  };
}

function RuleEditor({
  draft,
  triggers,
  onChange,
  onClose,
  onSaved,
}: {
  draft: Draft | null;
  triggers: Trigger[];
  onChange: (draft: Draft) => void;
  onClose: () => void;
  onSaved: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [validation, setValidation] = useState<RuleValidation | null>(null);

  useEffect(() => {
    setError(null);
    setValidation(null);
  }, [draft?.id]);

  if (!draft) return <Modal open={false} onClose={onClose} title="Rule">{null}</Modal>;
  const set = (patch: Partial<Draft>) => onChange({ ...draft, ...patch });

  const check = async () => {
    try {
      setValidation(
        await api.post<RuleValidation>('/rules/validate', { expression: draft.expression }),
      );
    } catch (e) {
      setError(errorText(e, 'Could not validate.'));
    }
  };

  const save = async () => {
    setBusy(true);
    setError(null);
    const body = {
      name: draft.name.trim(),
      expression: draft.expression.trim(),
      enabled: draft.enabled,
      triggerId: draft.triggerId === '' ? null : draft.triggerId,
      actionTriggerId:
        draft.triggerId === '' && draft.actionTriggerId !== '' ? draft.actionTriggerId : null,
      modes: draft.modes,
      schedule: scheduleOf(draft),
      confidenceBoost: Number(draft.confidenceBoost),
      cooldownSeconds: Number(draft.cooldownSeconds),
    };
    try {
      if (draft.id) await api.patch<Rule>(`/rules/${draft.id}`, body);
      else await api.post<Rule>('/rules', body);
      onSaved();
    } catch (e) {
      // Server-side validation (bad expression, limits) arrives as the message.
      setError(errorText(e, 'Could not save the rule.'));
    } finally {
      setBusy(false);
    }
  };

  const toggleMode = (mode: ArmingMode) =>
    set({
      modes: draft.modes.includes(mode)
        ? draft.modes.filter((m) => m !== mode)
        : [...draft.modes, mode],
    });
  const toggleDay = (day: number) =>
    set({
      days: draft.days.includes(day)
        ? draft.days.filter((d) => d !== day)
        : [...draft.days, day].sort(),
    });
  const setRange = (index: number, patch: Partial<{ from: string; to: string }>) =>
    set({ ranges: draft.ranges.map((r, i) => (i === index ? { ...r, ...patch } : r)) });

  return (
    <Modal
      open
      onClose={onClose}
      title={draft.id ? 'Edit rule' : 'New rule'}
      footer={
        <>
          <Button variant="secondary" onClick={onClose}>
            Cancel
          </Button>
          <Button
            onClick={() => void save()}
            disabled={
              busy ||
              draft.name.trim() === '' ||
              draft.expression.trim() === '' ||
              draft.modes.length === 0
            }
          >
            {busy ? 'Saving...' : 'Save'}
          </Button>
        </>
      }
    >
      <div className="space-y-4">
        {error && <Alert tone="danger">{error}</Alert>}
        <Field label="Name">
          <Input
            value={draft.name}
            maxLength={120}
            onChange={(e) => set({ name: e.target.value })}
          />
        </Field>
        <Field
          label="Condition"
          hint='For example: arming.mode == "AWAY" and sensor_then_event("Front door", "Hallway", 30)'
        >
          <textarea
            className="min-h-24 w-full rounded-lg border border-slate-300 p-2 font-mono text-xs"
            value={draft.expression}
            maxLength={500}
            onChange={(e) => {
              setValidation(null);
              set({ expression: e.target.value });
            }}
          />
        </Field>
        <div className="flex items-center gap-3">
          <Button
            variant="secondary"
            onClick={() => void check()}
            disabled={draft.expression.trim() === ''}
          >
            Check condition
          </Button>
          {validation?.valid && (
            <Badge tone="success">valid, look-back {validation.windowSeconds}s</Badge>
          )}
          {validation && !validation.valid && (
            <span className="text-xs text-red-700">{validation.error}</span>
          )}
        </div>

        <Field label="Active in modes">
          <div className="flex gap-4">
            {ARMING_MODES.map((mode) => (
              <label key={mode} className="flex items-center gap-1.5 text-sm">
                <input
                  type="checkbox"
                  checked={draft.modes.includes(mode)}
                  onChange={() => toggleMode(mode)}
                />
                {mode.toLowerCase()}
              </label>
            ))}
          </div>
        </Field>

        <Field label="Attach to trigger" hint="Leave empty for a standalone rule. A standalone rule records a firing and a live message, and can also run the actions of a trigger you pick below.">
          <Select value={draft.triggerId} onChange={(e) => set({ triggerId: e.target.value })}>
            <option value="">Standalone</option>
            {triggers.map((t) => (
              <option key={t.id} value={t.id}>
                {t.name}
              </option>
            ))}
          </Select>
        </Field>

        {draft.triggerId === '' && (
          <Field label="Run actions of trigger" hint="When the rule fires, the actions of this trigger run with the same tiers, confirmation and cooldown as a detection. Leave empty to only record the firing.">
            <Select value={draft.actionTriggerId} onChange={(e) => set({ actionTriggerId: e.target.value })}>
              <option value="">None</option>
              {triggers.map((t) => (
                <option key={t.id} value={t.id}>
                  {t.name}
                </option>
              ))}
            </Select>
          </Field>
        )}

        <div className="grid grid-cols-2 gap-3">
          <Field label="Confidence boost" hint="0 to 0.3">
            <Input
              type="number"
              min={0}
              max={0.3}
              step={0.05}
              value={draft.confidenceBoost}
              onChange={(e) => set({ confidenceBoost: e.target.value })}
            />
          </Field>
          <Field label="Cooldown (seconds)">
            <Input
              type="number"
              min={0}
              max={86400}
              value={draft.cooldownSeconds}
              onChange={(e) => set({ cooldownSeconds: e.target.value })}
            />
          </Field>
        </div>

        <div className="flex items-center gap-3">
          <Toggle
            label="Limit to a schedule"
            checked={draft.useSchedule}
            onChange={(value) => set({ useSchedule: value })}
          />
          <span className="text-sm text-slate-700">Limit to a schedule</span>
        </div>
        {draft.useSchedule && (
          <div className="space-y-3 rounded-lg border border-slate-200 p-3">
            <Field label="Time zone" hint="IANA name, for example Africa/Lagos. Empty uses the source zone.">
              <Input value={draft.tz} onChange={(e) => set({ tz: e.target.value })} />
            </Field>
            <Field label="Days" hint="None selected means every day.">
              <div className="flex flex-wrap gap-3">
                {WEEKDAYS.map((label, index) => (
                  <label key={label} className="flex items-center gap-1 text-sm">
                    <input
                      type="checkbox"
                      checked={draft.days.includes(index + 1)}
                      onChange={() => toggleDay(index + 1)}
                    />
                    {label}
                  </label>
                ))}
              </div>
            </Field>
            <Field label="Time ranges" hint="None means all day. Use HH:MM.">
              <div className="space-y-2">
                {draft.ranges.map((range, index) => (
                  <div key={index} className="flex items-center gap-2">
                    <Input
                      value={range.from}
                      placeholder="22:00"
                      onChange={(e) => setRange(index, { from: e.target.value })}
                    />
                    <span className="text-xs text-slate-500">to</span>
                    <Input
                      value={range.to}
                      placeholder="06:00"
                      onChange={(e) => setRange(index, { to: e.target.value })}
                    />
                    <Button
                      variant="secondary"
                      onClick={() => set({ ranges: draft.ranges.filter((_, i) => i !== index) })}
                    >
                      Remove
                    </Button>
                  </div>
                ))}
                <Button
                  variant="secondary"
                  onClick={() => set({ ranges: [...draft.ranges, { from: '', to: '' }] })}
                >
                  Add range
                </Button>
              </div>
            </Field>
          </div>
        )}

        <div className="flex items-center gap-3">
          <Toggle label="Enabled" checked={draft.enabled} onChange={(v) => set({ enabled: v })} />
          <span className="text-sm text-slate-700">Enabled</span>
        </div>
      </div>
    </Modal>
  );
}

function RulesView() {
  const { canManage } = useAuth();
  const [items, setItems] = useState<Rule[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [triggers, setTriggers] = useState<Trigger[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadingMore, setLoadingMore] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [deleting, setDeleting] = useState<Rule | null>(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async (after: string | null) => {
    const query = new URLSearchParams({ limit: String(PAGE_SIZE) });
    if (after) query.set('cursor', after);
    try {
      const page = await api.get<Page<Rule>>(`/rules?${query.toString()}`);
      setItems((current) => (after ? [...current, ...page.items] : page.items));
      setCursor(page.nextCursor);
      setError(null);
    } catch (e) {
      setError(errorText(e, 'Could not load rules.'));
    }
  }, []);

  useEffect(() => {
    void load(null).finally(() => setLoading(false));
    api
      .get<{ items: Trigger[] }>('/triggers')
      .then((r) => setTriggers(r.items))
      .catch(() => setTriggers([]));
  }, [load]);

  const more = async () => {
    setLoadingMore(true);
    await load(cursor);
    setLoadingMore(false);
  };

  const remove = async () => {
    if (!deleting) return;
    setBusy(true);
    try {
      await api.delete<{ ok: boolean }>(`/rules/${deleting.id}`);
      setDeleting(null);
      await load(null);
    } catch (e) {
      setError(errorText(e, 'Could not delete the rule.'));
    } finally {
      setBusy(false);
    }
  };

  const toggle = async (rule: Rule, enabled: boolean) => {
    try {
      await api.patch<Rule>(`/rules/${rule.id}`, { enabled });
      await load(null);
    } catch (e) {
      setError(errorText(e, 'Could not update the rule.'));
    }
  };

  if (loading) {
    return (
      <div className="grid place-items-center py-24">
        <Spinner className="size-8 text-slate-400" />
      </div>
    );
  }

  const triggerName = (id: string | null) =>
    id === null ? 'standalone' : (triggers.find((t) => t.id === id)?.name ?? 'trigger');

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold text-slate-900">Rules</h1>
          <p className="mt-1 text-sm text-slate-500">
            Conditions that combine cameras, sensors, time and the arming mode.
          </p>
        </div>
        {canManage && <Button onClick={() => setDraft(emptyDraft())}>New rule</Button>}
      </div>

      <ArmingControl />

      {error && <Alert tone="danger">{error}</Alert>}

      <Card>
        {items.length === 0 ? (
          <EmptyState
            title="No rules yet"
            description="Create a rule to require, for example, a door opening and a person on camera."
          />
        ) : (
          <ul className="divide-y divide-slate-100">
            {items.map((rule) => (
              <li
                key={rule.id}
                className="flex flex-wrap items-center justify-between gap-3 px-4 py-4 sm:px-5"
              >
                <div className="min-w-0">
                  <p className="truncate text-sm font-medium text-slate-900">{rule.name}</p>
                  <p className="mt-0.5 truncate font-mono text-xs text-slate-500">
                    {rule.expression}
                  </p>
                  <p className="mt-0.5 text-xs text-slate-400">
                    {rule.modes.map((m) => m.toLowerCase()).join(', ')} · {triggerName(rule.triggerId)}
                    {rule.schedule ? ' · scheduled' : ''}
                    {rule.lastFiredAt ? ` · fired ${formatRelative(rule.lastFiredAt)}` : ''}
                  </p>
                </div>
                <div className="flex items-center gap-2">
                  <Toggle
                    label={`Enable ${rule.name}`}
                    checked={rule.enabled}
                    disabled={!canManage}
                    onChange={(value) => void toggle(rule, value)}
                  />
                  {canManage && (
                    <>
                      <Button variant="secondary" onClick={() => setDraft(draftFrom(rule))}>
                        Edit
                      </Button>
                      <Button variant="secondary" onClick={() => setDeleting(rule)}>
                        Delete
                      </Button>
                    </>
                  )}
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

      <RuleEditor
        draft={draft}
        triggers={triggers}
        onChange={setDraft}
        onClose={() => setDraft(null)}
        onSaved={() => {
          setDraft(null);
          void load(null);
        }}
      />

      <Modal
        open={deleting !== null}
        onClose={() => setDeleting(null)}
        title="Delete rule"
        footer={
          <>
            <Button variant="secondary" onClick={() => setDeleting(null)}>
              Cancel
            </Button>
            <Button variant="danger" onClick={() => void remove()} disabled={busy}>
              {busy ? 'Deleting...' : 'Delete'}
            </Button>
          </>
        }
      >
        <p className="text-sm text-slate-700">Delete {deleting?.name}? This cannot be undone.</p>
      </Modal>
    </div>
  );
}
