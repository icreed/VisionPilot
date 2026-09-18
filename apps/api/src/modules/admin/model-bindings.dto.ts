import { z } from 'zod';

export const createBindingSchema = z.object({
  /** Null/omitted = the default binding for this capability. */
  presetId: z.string().optional().nullable(),
  capability: z.enum(['OBJECT_DETECTION', 'POSE_ESTIMATION', 'VISION_LANGUAGE']),
  provider: z.enum([
    'INTERNAL_YOLO',
    'INTERNAL_POSE',
    'VLM_ANTHROPIC',
    'VLM_OPENAI',
    'VLM_GOOGLE',
  ]),
  /** Weights filename, hosted model id, or fine-tuned checkpoint reference. */
  modelRef: z.string().min(1),
  params: z.record(z.unknown()).optional(),
  notes: z.string().max(1000).optional(),
  /** Defaults to false so a new version can be staged before serving traffic. */
  activate: z.boolean().default(false),
});
export type CreateBindingDto = z.infer<typeof createBindingSchema>;

export const updateBindingSchema = z.object({
  modelRef: z.string().min(1).optional(),
  params: z.record(z.unknown()).optional(),
  notes: z.string().max(1000).optional(),
  isActive: z.boolean().optional(),
});
export type UpdateBindingDto = z.infer<typeof updateBindingSchema>;
