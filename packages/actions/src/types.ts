import type { ZodType, ZodTypeDef } from 'zod';
import type { ActionContext, ActionResult, ActionTier } from '@visionpilot/shared';

/**
 * Config arrives as untrusted JSON (from the database or the API), so the schema's
 * input side is `unknown`; parsing is what narrows it to `C`. Declaring it this way
 * also keeps schemas that use `.default()` assignable, since their input type has
 * optional fields while their output type does not.
 */
export type ConfigSchema<C> = ZodType<C, ZodTypeDef, unknown>;

/** Must match the Prisma ActionType enum. */
export type ActionTypeId =
  | 'EMAIL'
  | 'SMS'
  | 'VOICE'
  | 'PUSH'
  | 'WEBHOOK'
  | 'RELAY';

/**
 * A thing VisionPilot can do when a trigger matches.
 *
 * Contract rules:
 *  - `resolveTargets` and `execute` are separate so the orchestrator can create one
 *    ActionDelivery row per recipient *before* sending. Fan-out to five numbers
 *    yields five independently retryable rows, and a partial failure is visible
 *    instead of hidden behind a single aggregate status.
 *  - `execute` handles exactly one target and must be safe to call twice for the
 *    same (event, action, target) — the orchestrator's idempotency key is the
 *    primary guard, but handlers should not hold side effects beyond the send.
 *  - `tier` decides whether the orchestrator may fire without a human. Anything
 *    hard to reverse must be HIGH_CONSEQUENCE.
 */
export interface ActionHandler<C = unknown> {
  type: ActionTypeId;
  label: string;
  description: string;

  tier: ActionTier;

  /** Validates TriggerAction.config; the web builder renders its form from this. */
  configSchema: ConfigSchema<C>;
  defaultConfig: C;

  /** Can this channel carry a still image? Drives the includeThumbnail toggle. */
  supportsThumbnail: boolean;
  /** Can it carry video (inline or by link)? Drives the includeClip toggle. */
  supportsClip: boolean;

  /**
   * Expand config into concrete destinations — email addresses, E.164 numbers,
   * device ids. Must be deterministic: the orchestrator derives idempotency keys
   * from these values.
   */
  resolveTargets(config: C): string[];

  execute(input: {
    ctx: ActionContext;
    config: C;
    target: string;
    /** True to render and log without contacting a provider. */
    dryRun: boolean;
  }): Promise<ActionResult>;
}

/** Serialisable descriptor for the web app. */
export interface ActionDescriptor {
  type: ActionTypeId;
  label: string;
  description: string;
  tier: ActionTier;
  supportsThumbnail: boolean;
  supportsClip: boolean;
  defaultConfig: unknown;
  configJsonSchema: unknown;
  /** False for types that are registered but not yet shippable. */
  available: boolean;
}

/**
 * Map an HTTP status onto retry semantics.
 *
 * 429 and 5xx are transient. Other 4xx are permanent — an invalid email address or
 * an unsubscribed number will never succeed, and retrying burns the attempt budget
 * that a genuinely transient failure needs.
 */
export function isRetryableStatus(status: number): boolean {
  return status === 429 || status >= 500;
}

export function formatConfidence(confidence: number): string {
  return `${Math.round(confidence * 100)}%`;
}

/** Human-readable timestamp in the viewer's zone. */
export function formatCapturedAt(at: Date, timezone = 'UTC'): string {
  return new Intl.DateTimeFormat('en-GB', {
    timeZone: timezone,
    dateStyle: 'medium',
    timeStyle: 'medium',
  }).format(at);
}
