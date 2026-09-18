import { z } from 'zod';
import {
  detectionSchema,
  inferencePlanSchema,
  poseSchema,
  vlmVerdictSchema,
  PIPELINE_STAGES,
} from './types';
import { polygonSchema } from './geometry';
import { scheduleSchema } from './schedule';

/**
 * Wire contracts for the Redis Streams bus.
 *
 * Both sides validate on read. A schema mismatch between a deployed TS service and a
 * deployed Python worker then surfaces as a clear validation error on one message,
 * instead of silent data corruption across the fleet.
 *
 * Redis stream fields are flat strings, so each payload travels as JSON under a
 * single `data` field. See `encodeStreamMessage` / `decodeStreamMessage`.
 */

// ---------------- api -> workers (config cache) ----------------

/**
 * Everything a worker needs about one camera, published by the API whenever
 * configuration changes and cached in Redis.
 *
 * Plans are precomputed here, on the TypeScript side, by calling each preset's
 * buildInferencePlan. That is what lets the Python worker stay free of preset logic.
 */
export const triggerBundleEntrySchema = z.object({
  id: z.string(),
  presetId: z.string(),
  enabled: z.boolean(),
  confidenceThreshold: z.number().min(0).max(1),
  cooldownSeconds: z.number().int().min(0),
  contextPrompt: z.string().nullable(),
  /** Already validated against the preset's configSchema by the API. */
  config: z.record(z.unknown()),
  schedule: scheduleSchema.nullable(),
  zones: z.array(
    z.object({ id: z.string(), name: z.string(), polygon: polygonSchema }),
  ),
  plan: inferencePlanSchema,
});
export type TriggerBundleEntry = z.infer<typeof triggerBundleEntrySchema>;

export const triggerBundleSchema = z.object({
  v: z.literal(1),
  sourceId: z.string(),
  orgId: z.string(),
  /** Decrypted only in worker memory; never persisted or logged. */
  streamUrl: z.string(),
  sampleFps: z.number().positive(),
  burstFps: z.number().positive(),
  timezone: z.string(),
  triggers: z.array(triggerBundleEntrySchema),
  /** Bumped on every publish so workers can detect a stale cache. */
  revision: z.number().int(),
});
export type TriggerBundle = z.infer<typeof triggerBundleSchema>;

// ---------------- ingest -> inference ----------------

export const candidateFrameSchema = z.object({
  v: z.literal(1),
  sourceId: z.string(),
  orgId: z.string(),
  /** ms since epoch, capture time at the camera, not processing time. */
  capturedAtMs: z.number().int(),
  /** S3/R2 key of the JPEG that passed Stage 0. */
  frameKey: z.string(),
  frameWidth: z.number().int().positive(),
  frameHeight: z.number().int().positive(),
  /** 0..1 fraction of the frame that changed. */
  motionScore: z.number().min(0).max(1),
  /** Triggers to evaluate against this frame; already schedule-filtered by ingest. */
  triggerIds: z.array(z.string()).min(1),
});
export type CandidateFrame = z.infer<typeof candidateFrameSchema>;

// ---------------- inference -> api ----------------

/**
 * Raw cascade output for one (frame, trigger) pair.
 *
 * Deliberately carries no verdict. The API runs the preset's `interpret()` over this
 * to decide matched/confidence/summary, because that logic is preset-specific and
 * must not be duplicated in Python.
 */
export const inferenceResultSchema = z.object({
  v: z.literal(1),
  orgId: z.string(),
  sourceId: z.string(),
  triggerId: z.string(),
  capturedAtMs: z.number().int(),
  /** Deepest stage actually executed — the cascade audit trail. */
  deepestStage: z.enum(PIPELINE_STAGES),
  frameKey: z.string(),
  frameWidth: z.number().int().positive(),
  frameHeight: z.number().int().positive(),
  motionScore: z.number().min(0).max(1).optional(),

  detections: z.array(detectionSchema).optional(),
  poses: z.array(poseSchema).optional(),
  vlm: vlmVerdictSchema.optional(),

  /**
   * Binding id per capability that actually ran. Lets the API attribute an event to
   * the model that produced it, for per-model quality stats and rollback.
   */
  bindingIds: z
    .object({
      OBJECT_DETECTION: z.string().nullable().optional(),
      POSE_ESTIMATION: z.string().nullable().optional(),
      VISION_LANGUAGE: z.string().nullable().optional(),
    })
    .optional(),

  /** Total wall-clock ms in the cascade; watch for GPU saturation. */
  latencyMs: z.number().optional(),
  /** Non-fatal stage errors, so a partial result is still actionable. */
  errors: z.array(z.string()).optional(),
});
export type InferenceResult = z.infer<typeof inferenceResultSchema>;

// ---------------- api -> ingest ----------------

export const clipRequestSchema = z.object({
  v: z.literal(1),
  eventId: z.string(),
  orgId: z.string(),
  sourceId: z.string(),
  /** Clip is centred here; ingest cuts [center - pre, center + post]. */
  centerMs: z.number().int(),
  preSeconds: z.number().min(0).max(30),
  postSeconds: z.number().min(0).max(30),
  /** Destination key, so the API can persist the row before the clip exists. */
  storageKey: z.string(),
});
export type ClipRequest = z.infer<typeof clipRequestSchema>;

export const clipReadySchema = z.object({
  v: z.literal(1),
  eventId: z.string(),
  ok: z.boolean(),
  storageKey: z.string().nullable(),
  durationMs: z.number().int().nullable(),
  bytes: z.number().int().nullable(),
  width: z.number().int().nullable().optional(),
  height: z.number().int().nullable().optional(),
  error: z.string().nullable().optional(),
});
export type ClipReady = z.infer<typeof clipReadySchema>;

// ---------------- api -> ingest (fleet control) ----------------

export const sourceControlSchema = z.object({
  v: z.literal(1),
  action: z.enum(['UPSERT', 'REMOVE', 'RELOAD_TRIGGERS']),
  sourceId: z.string(),
  orgId: z.string(),
});
export type SourceControl = z.infer<typeof sourceControlSchema>;

// ---------------- api -> inference (model routing) ----------------

export const modelRoutingEntrySchema = z.object({
  bindingId: z.string(),
  /** Null = the default binding for this capability. */
  presetId: z.string().nullable(),
  capability: z.enum(['OBJECT_DETECTION', 'POSE_ESTIMATION', 'VISION_LANGUAGE']),
  provider: z.enum([
    'INTERNAL_YOLO',
    'INTERNAL_POSE',
    'VLM_ANTHROPIC',
    'VLM_OPENAI',
    'VLM_GOOGLE',
  ]),
  modelRef: z.string(),
  params: z.record(z.unknown()),
});
export type ModelRoutingEntry = z.infer<typeof modelRoutingEntrySchema>;

/**
 * The active routing table, cached at `vp:model-routing`.
 *
 * Published by the API so the GPU workers never hold database credentials, and so
 * promoting a model is a single Redis write that the whole fleet observes at once
 * instead of a rolling restart.
 */
export const modelRoutingSchema = z.object({
  v: z.literal(1),
  revision: z.number().int(),
  entries: z.array(modelRoutingEntrySchema),
});
export type ModelRouting = z.infer<typeof modelRoutingSchema>;

// ---------------- helpers ----------------

export function encodeStreamMessage(payload: unknown): Record<string, string> {
  return { data: JSON.stringify(payload) };
}

/**
 * Parse and validate a stream message. Throws on malformed input — callers should
 * catch, log, and ACK the message anyway, so one bad payload cannot block a consumer
 * group forever (poison-pill protection).
 */
export function decodeStreamMessage<T extends z.ZodTypeAny>(
  schema: T,
  fields: Record<string, string>,
): z.infer<T> {
  const raw = fields.data;
  if (!raw) throw new Error('Stream message missing "data" field');
  return schema.parse(JSON.parse(raw));
}
