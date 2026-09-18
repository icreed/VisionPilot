import { z } from 'zod';
import { scheduleSchema } from '@visionpilot/shared';

export const createTriggerSchema = z.object({
  sourceId: z.string().min(1),
  name: z.string().min(1).max(120),
  presetId: z.string().min(1),
  /** The "Add Context" box. Capped because it is interpolated into a VLM prompt. */
  contextPrompt: z.string().max(2000).optional().nullable(),
  /** Validated against the preset's own configSchema in the service. */
  config: z.record(z.unknown()).optional(),
  confidenceThreshold: z.number().min(0).max(1).optional(),
  cooldownSeconds: z.number().int().min(0).max(86_400).optional(),
  schedule: scheduleSchema.optional().nullable(),
  zoneIds: z.array(z.string()).default([]),
  enabled: z.boolean().default(true),
});
export type CreateTriggerDto = z.infer<typeof createTriggerSchema>;

export const updateTriggerSchema = createTriggerSchema
  .partial()
  // Moving a trigger between cameras would invalidate its zones and its dwell
  // state; deleting and recreating is clearer than silently resetting both.
  .omit({ sourceId: true, presetId: true });
export type UpdateTriggerDto = z.infer<typeof updateTriggerSchema>;

export const createActionSchema = z.object({
  type: z.enum(['EMAIL', 'SMS', 'VOICE', 'PUSH', 'WEBHOOK', 'RELAY']),
  /** Validated against the handler's configSchema in the service. */
  config: z.record(z.unknown()),
  includeThumbnail: z.boolean().default(true),
  includeClip: z.boolean().default(false),
  escalateAfterSeconds: z.number().int().min(10).max(3600).optional().nullable(),
  position: z.number().int().min(0).max(50).optional(),
  enabled: z.boolean().default(true),
});
export type CreateActionDto = z.infer<typeof createActionSchema>;

export const updateActionSchema = createActionSchema.partial().omit({ type: true });
export type UpdateActionDto = z.infer<typeof updateActionSchema>;

export const testTriggerSchema = z.object({
  /** Fire the configured actions with a synthetic event, to verify delivery. */
  dispatchActions: z.boolean().default(false),
});
export type TestTriggerDto = z.infer<typeof testTriggerSchema>;
