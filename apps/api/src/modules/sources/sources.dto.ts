import { z } from 'zod';
import { polygonSchema } from '@visionpilot/shared';

/**
 * Only RTSP/RTSPS is accepted. Rejecting other schemes here is a security control,
 * not just validation: without it the URL becomes an SSRF primitive — file://,
 * http:// to a metadata endpoint, and so on, fetched by our own workers.
 */
const streamUrlSchema = z
  .string()
  .min(1)
  .refine(
    (value) => /^rtsps?:\/\//i.test(value),
    'Stream URL must start with rtsp:// or rtsps://',
  )
  .refine((value) => {
    try {
      new URL(value);
      return true;
    } catch {
      return false;
    }
  }, 'Stream URL is not a valid URL');

export const createSourceSchema = z.object({
  name: z.string().min(1).max(120),
  location: z.string().max(200).optional(),
  kind: z.enum(['RTSP_DIRECT', 'CONNECTOR', 'EDGE_AGENT']).default('RTSP_DIRECT'),
  streamUrl: streamUrlSchema,
  timezone: z.string().default('UTC'),
  sampleFps: z.number().min(0.2).max(30).default(3),
  burstFps: z.number().min(0.2).max(30).default(10),
});
export type CreateSourceDto = z.infer<typeof createSourceSchema>;

export const updateSourceSchema = createSourceSchema
  .partial()
  .omit({ kind: true })
  .extend({
    // Explicit enable/disable rather than a free-form status: the other states are
    // owned by the ingest worker's connection lifecycle, not by users.
    enabled: z.boolean().optional(),
  });
export type UpdateSourceDto = z.infer<typeof updateSourceSchema>;

export const createZoneSchema = z.object({
  name: z.string().min(1).max(80),
  polygon: polygonSchema,
  color: z
    .string()
    .regex(/^#[0-9a-fA-F]{6}$/, 'Use a hex colour like #2563eb')
    .default('#2563eb'),
});
export type CreateZoneDto = z.infer<typeof createZoneSchema>;

export const updateZoneSchema = createZoneSchema.partial();
export type UpdateZoneDto = z.infer<typeof updateZoneSchema>;
