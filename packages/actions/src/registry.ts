import { zodToJsonSchema } from 'zod-to-json-schema';
import type { ActionTier } from '@visionpilot/shared';
import type { ActionDescriptor, ActionHandler, ActionTypeId } from './types';
import { emailActionHandler } from './handlers/email';
import { smsActionHandler } from './handlers/sms';

/**
 * The action catalog.
 *
 * Adding a trigger action is: write one file implementing ActionHandler, append it
 * here. The orchestrator picks it up, the trigger builder renders its config form
 * from `configSchema`, and tier enforcement applies automatically. No other file
 * changes — this is the extension point the whole action layer is built around.
 */
const HANDLER_LIST: ActionHandler<any>[] = [emailActionHandler, smsActionHandler];

const registry = new Map<ActionTypeId, ActionHandler<any>>();

for (const handler of HANDLER_LIST) {
  if (registry.has(handler.type)) {
    throw new Error(`Duplicate action handler: ${handler.type}`);
  }
  registry.set(handler.type, handler);
}

/**
 * Types the schema and UI know about but that have no handler yet. Surfaced to the
 * web app as unavailable so the roadmap is visible without pretending they work.
 * Each becomes a real entry above by adding one file.
 */
export const PLANNED_ACTIONS: {
  type: ActionTypeId;
  label: string;
  description: string;
  tier: ActionTier;
}[] = [
  {
    type: 'VOICE',
    label: 'Place a phone call',
    description:
      'Calls a number and reads the alert aloud. The right escalation step when an SMS goes unacknowledged.',
    tier: 'NOTIFY',
  },
  {
    type: 'PUSH',
    label: 'Push to the mobile app',
    description:
      'Sends the alert with snapshot and clip to the VisionPilot mobile app.',
    tier: 'NOTIFY',
  },
  {
    type: 'WEBHOOK',
    label: 'Call a webhook',
    description:
      'POSTs the event payload to your own endpoint for custom integrations.',
    tier: 'NOTIFY',
  },
  {
    type: 'RELAY',
    label: 'Switch a hardware device',
    description:
      'Sends a boolean to an IoT relay to drive an alarm, strobe, gate, or lock. Requires an on-premise connector.',
    // Physical world, so it can never be a NOTIFY. Devices flagged
    // requiresConfirmation escalate this to HIGH_CONSEQUENCE at dispatch time.
    tier: 'PHYSICAL',
  },
];

export function getActionHandler(
  type: ActionTypeId,
): ActionHandler<any> | undefined {
  return registry.get(type);
}

export function requireActionHandler(type: ActionTypeId): ActionHandler<any> {
  const handler = registry.get(type);
  if (!handler) {
    throw new Error(
      `No handler registered for action type "${type}". Available: ${[
        ...registry.keys(),
      ].join(', ')}`,
    );
  }
  return handler;
}

export function listActionHandlers(): ActionHandler<any>[] {
  return [...registry.values()];
}

/** Catalog for the web app: implemented handlers first, then the roadmap. */
export function describeActions(): ActionDescriptor[] {
  const implemented = listActionHandlers().map<ActionDescriptor>((handler) => ({
    type: handler.type,
    label: handler.label,
    description: handler.description,
    tier: handler.tier,
    supportsThumbnail: handler.supportsThumbnail,
    supportsClip: handler.supportsClip,
    defaultConfig: handler.defaultConfig,
    configJsonSchema: zodToJsonSchema(handler.configSchema as never, {
      target: 'jsonSchema7',
      $refStrategy: 'none',
    }),
    available: true,
  }));

  const planned = PLANNED_ACTIONS.map<ActionDescriptor>((p) => ({
    ...p,
    supportsThumbnail: false,
    supportsClip: false,
    defaultConfig: {},
    configJsonSchema: {},
    available: false,
  }));

  return [...implemented, ...planned];
}

export function parseActionConfig(type: ActionTypeId, config: unknown): unknown {
  return requireActionHandler(type).configSchema.parse(config ?? {});
}

/**
 * Does this action need a human before it runs?
 *
 * HIGH_CONSEQUENCE always does. The `deviceRequiresConfirmation` flag lets a single
 * device escalate an otherwise-PHYSICAL action — a strobe can fire on its own, a
 * door lock on the same handler cannot.
 */
export function requiresHumanConfirmation(
  tier: ActionTier,
  deviceRequiresConfirmation = false,
): boolean {
  return tier === 'HIGH_CONSEQUENCE' || deviceRequiresConfirmation;
}

/** Dry-run unless explicitly disabled, so a misconfigured deploy cannot spam people. */
export function isDryRun(): boolean {
  return process.env.NOTIFICATIONS_DRY_RUN !== 'false';
}
