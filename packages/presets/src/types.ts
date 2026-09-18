import type { ZodType, ZodTypeDef } from 'zod';
import type {
  Capability,
  InferencePlan,
  PresetState,
  PresetVerdict,
  StageResults,
  ZoneRef,
} from '@visionpilot/shared';

/**
 * Config schemas use `.default()` extensively, which makes a schema's *input* type
 * (fields optional) differ from its *output* type (fields filled in). The input is
 * declared as `unknown` because configs arrive as untrusted JSON from the database
 * or the API, and parsing is exactly what narrows them to `C`.
 */
export type ConfigSchema<C> = ZodType<C, ZodTypeDef, unknown>;

/** Grouping for the preset picker in the trigger builder. */
export type PresetCategory =
  | 'INTRUSION'
  | 'SAFETY'
  | 'OPERATIONS'
  | 'ASSET';

export interface PresetEvaluationInput<C> {
  triggerId: string;
  config: C;
  /** The user's "Add Context" text. Null when unset or unsupported. */
  contextPrompt?: string | null;
  /** Zones attached to the trigger. Empty = evaluate the whole frame. */
  zones: ZoneRef[];
  /** Everything the cascade produced for this frame. */
  results: StageResults;
  /** Cross-frame scratch space (dwell timers, track history). */
  state: PresetState;
}

/**
 * A detectable activity offered to users.
 *
 * Rules for every preset:
 *  - Declares a *capability*, never a model. The ModelRouter resolves the binding,
 *    which is what keeps model names off user-facing surfaces.
 *  - `summary` is user-facing copy and must never mention a provider or weights file.
 *  - `interpret` must be pure w.r.t. everything except `state`, so verdicts are
 *    reproducible when replaying stored frames during threshold tuning.
 */
export interface DetectorPreset<C = unknown> {
  /** Stable registry key, persisted on Trigger.presetId. Never rename. */
  id: string;
  label: string;
  description: string;
  category: PresetCategory;

  /** Deepest capability this preset can require. */
  capability: Capability;

  /** Does the "Add Context" box apply? Drives UI visibility. */
  supportsContext: boolean;

  /** Zones required, optional, or ignored. Drives the zone editor in the builder. */
  zoneRequirement: 'REQUIRED' | 'OPTIONAL' | 'UNUSED';

  /** Validates Trigger.config. The web builder renders its form from this. */
  configSchema: ConfigSchema<C>;

  /** Sensible starting point shown when a user first picks the preset. */
  defaultConfig: C;

  /** Recommended Trigger.confidenceThreshold when this preset is selected. */
  defaultConfidenceThreshold: number;
  /** Recommended Trigger.cooldownSeconds. */
  defaultCooldownSeconds: number;

  /** What the cascade should run, given this configuration. */
  buildInferencePlan(input: {
    config: C;
    contextPrompt?: string | null;
  }): InferencePlan;

  /** Turn raw stage output into a decision. */
  interpret(input: PresetEvaluationInput<C>): Promise<PresetVerdict>;
}

/** Shape exposed to the web app — no functions, safe to serialise. */
export interface PresetDescriptor {
  id: string;
  label: string;
  description: string;
  category: PresetCategory;
  capability: Capability;
  supportsContext: boolean;
  zoneRequirement: 'REQUIRED' | 'OPTIONAL' | 'UNUSED';
  defaultConfig: unknown;
  defaultConfidenceThreshold: number;
  defaultCooldownSeconds: number;
  /** JSON Schema rendering of configSchema, for the dynamic config form. */
  configJsonSchema: unknown;
}
