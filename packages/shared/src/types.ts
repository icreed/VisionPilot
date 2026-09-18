import { z } from 'zod';
import { boxSchema, polygonSchema } from './geometry';

// ------------------------------------------------------------------
// Capability + provider. Kept as string unions here (rather than importing the
// Prisma enums) so the Python workers can share the same vocabulary without the
// TS client being in the loop. Values must match the Prisma enums exactly.
// ------------------------------------------------------------------

export const CAPABILITIES = [
  'OBJECT_DETECTION',
  'POSE_ESTIMATION',
  'VISION_LANGUAGE',
] as const;
export type Capability = (typeof CAPABILITIES)[number];

export const PIPELINE_STAGES = [
  'STAGE_0_MOTION',
  'STAGE_1_DETECT',
  'STAGE_2_SPECIALIST',
  'STAGE_3_VLM',
] as const;
export type PipelineStage = (typeof PIPELINE_STAGES)[number];

export const ACTION_TIERS = ['NOTIFY', 'PHYSICAL', 'HIGH_CONSEQUENCE'] as const;
export type ActionTier = (typeof ACTION_TIERS)[number];

// ------------------------------------------------------------------
// Raw model outputs
// ------------------------------------------------------------------

export const detectionSchema = z.object({
  /** COCO-style class label, e.g. "person", "car". */
  label: z.string(),
  confidence: z.number().min(0).max(1),
  box: boxSchema,
  /** Stable id across frames when the worker is tracking. */
  trackId: z.string().optional(),
});
export type Detection = z.infer<typeof detectionSchema>;

export const keypointSchema = z.object({
  name: z.string(),
  x: z.number(),
  y: z.number(),
  confidence: z.number().min(0).max(1),
});
export type Keypoint = z.infer<typeof keypointSchema>;

export const poseSchema = z.object({
  box: boxSchema,
  confidence: z.number().min(0).max(1),
  keypoints: z.array(keypointSchema),
  trackId: z.string().optional(),
});
export type Pose = z.infer<typeof poseSchema>;

/** Structured verdict we require back from a Stage 3 vision-language model. */
export const vlmVerdictSchema = z.object({
  matches: z.boolean(),
  confidence: z.number().min(0).max(1),
  /** One user-facing sentence. Must not mention the model or provider. */
  explanation: z.string(),
});
export type VlmVerdict = z.infer<typeof vlmVerdictSchema>;

// ------------------------------------------------------------------
// Preset <-> inference contract
// ------------------------------------------------------------------

/**
 * What a preset asks the cascade to do.
 *
 * This is the seam between the two languages. Preset logic — which stages to run,
 * and how to read their output — is TypeScript and lives in exactly one place. The
 * Python workers are deliberately dumb executors: they receive a plan, run the
 * models it names by *capability*, apply its declarative gates for early exit, and
 * return raw output. They hold no preset-specific logic, so there is never a second
 * implementation of a detection rule drifting out of sync.
 *
 * A plan never names a model. The ModelRouter resolves capability -> ModelBinding at
 * execution time, which is what keeps model names off user-facing surfaces.
 *
 * Declared with Zod (not a bare interface) because the plan crosses the language
 * boundary and the Python side validates it on read.
 */
export const stage1RequestSchema = z.object({
  stage: z.literal('STAGE_1_DETECT'),
  capability: z.literal('OBJECT_DETECTION'),
  /** Early exit if none of these classes are present above minConfidence. */
  classes: z.array(z.string()),
  minConfidence: z.number().min(0).max(1),
});

export const stage2RequestSchema = z.object({
  stage: z.literal('STAGE_2_SPECIALIST'),
  capability: z.literal('POSE_ESTIMATION'),
  minConfidence: z.number().min(0).max(1),
});

export const stage3RequestSchema = z.object({
  stage: z.literal('STAGE_3_VLM'),
  capability: z.literal('VISION_LANGUAGE'),
  /** Preset-authored question, with the user's context already interpolated. */
  prompt: z.string(),
  userContext: z.string().optional(),
  maxFrames: z.number().int().positive(),
  /**
   * Declarative cost gate. Skip the VLM call unless a Stage 1 detection registers
   * against one of the trigger's zones by at least this ratio.
   *
   * Stage 3 is the only stage that costs real money per invocation, and without this
   * gate a person walking past *outside* the monitored zone buys a VLM call on every
   * sampled frame. It lives in the plan rather than in the worker so the preset remains
   * the only thing making decisions — the worker just applies the number.
   *
   * Omit to disable the gate.
   */
  requireZoneOverlap: z.number().min(0).max(1).optional(),
});

export const inferenceStageRequestSchema = z.discriminatedUnion('stage', [
  stage1RequestSchema,
  stage2RequestSchema,
  stage3RequestSchema,
]);
export type InferenceStageRequest = z.infer<typeof inferenceStageRequestSchema>;

export const inferencePlanSchema = z.object({
  stages: z.array(inferenceStageRequestSchema),
});
export type InferencePlan = z.infer<typeof inferencePlanSchema>;

/** Everything the cascade gathered, handed to a preset's interpret(). */
export interface StageResults {
  motionScore?: number;
  detections?: Detection[];
  poses?: Pose[];
  vlm?: VlmVerdict;
  /** ms since epoch of the analysed frame. */
  capturedAtMs: number;
  frameWidth: number;
  frameHeight: number;
}

/** A preset's decision about one frame. */
export interface PresetVerdict {
  matched: boolean;
  confidence: number;
  /** User-facing one-liner for the event feed. Never names a model. */
  summary: string;
  /** Kept on the Event for tuning and as fine-tuning labels. */
  evidence?: Record<string, unknown>;
  /**
   * Preset wants more frames at burst rate — e.g. loitering has seen a person
   * but the dwell threshold is not yet met.
   */
  requestBurst?: boolean;
}

/** Runtime state a preset may need across frames (dwell timers, track history). */
export interface PresetState {
  get(key: string): Promise<string | null>;
  set(key: string, value: string, ttlSeconds: number): Promise<void>;
  delete(key: string): Promise<void>;
}

/** Zone as handed to a preset at evaluation time. */
export const zoneRefSchema = z.object({
  id: z.string(),
  name: z.string(),
  polygon: polygonSchema,
});
export type ZoneRef = z.infer<typeof zoneRefSchema>;

// ------------------------------------------------------------------
// Action contract
// ------------------------------------------------------------------

/** Read-only view of the event an action is reacting to. */
export interface ActionContext {
  eventId: string;
  orgId: string;
  triggerId: string;
  triggerName: string;
  sourceId: string;
  sourceName: string;
  sourceLocation?: string | null;
  presetLabel: string;
  summary: string;
  confidence: number;
  capturedAt: Date;
  /** Short-lived signed URLs. Absent if media is still muxing or disabled. */
  thumbnailUrl?: string | null;
  clipUrl?: string | null;
  /** Deep link into the web app for this event. */
  eventUrl: string;
  /** Recipient-specific ack link. */
  ackUrl?: string | null;
}

export interface ActionResult {
  ok: boolean;
  /** Provider-side id, for reconciling delivery webhooks. */
  providerMessageId?: string;
  error?: string;
  /**
   * False for permanent failures (invalid address, unsubscribed) so the
   * orchestrator stops burning retries on something that can never succeed.
   */
  retryable?: boolean;
}
