import { z } from 'zod';
import type { InferencePlan, Pose } from '@visionpilot/shared';
import type { DetectorPreset } from '../types';
import {
  blendVlmVerdict,
  bodyFlatness,
  clamp01,
  matchDetectionsToZones,
  torsoAngleFromVertical,
} from '../support';

const configSchema = z.object({
  /**
   * Torso angle from vertical, in degrees, above which the subject reads as
   * horizontal. 55° tolerates camera perspective without catching someone leaning.
   */
  torsoAngleDegrees: z.number().min(20).max(90).default(55),
  /**
   * Box width/height above which the subject occupies a horizontal footprint.
   * >1 means wider than tall.
   */
  minAspectRatio: z.number().min(0.5).max(5).default(1.2),
  /**
   * How far down the frame the body must be (0 = top, 1 = bottom). Filters out
   * upper-frame artefacts like reflections and people on a balcony.
   */
  groundProximity: z.number().min(0).max(1).default(0.6),
  minDetectionConfidence: z.number().min(0).max(1).default(0.35),
  minZoneOverlap: z.number().min(0).max(1).default(0.1),
  /** Strongly recommended — pose geometry alone over-triggers on crouching. */
  useVlmContext: z.boolean().default(true),
});

type Config = z.infer<typeof configSchema>;

/**
 * Person-down detection for elder care, lone workers, and industrial floors.
 *
 * Deliberately biased toward recall: a missed fall is far worse than an extra
 * notification, so the default threshold is low and the alert always carries a
 * clip for a human to judge. This is an alerting aid, never a medical device.
 *
 * Three independent signals are combined rather than trusted individually, because
 * each fails differently — pose keypoints drop out under occlusion, box aspect
 * ratio misreads camera angles, and vertical position misreads sloped floors.
 */
export const fallDetectedPreset: DetectorPreset<Config> = {
  id: 'fall_detected',
  label: 'Person down / fall detected',
  description:
    'Alerts when someone appears to have fallen and is lying on the ground. Biased toward catching real falls, so expect occasional false alarms — every alert includes a clip so you can judge in seconds.',
  category: 'SAFETY',
  capability: 'VISION_LANGUAGE',
  supportsContext: true,
  zoneRequirement: 'OPTIONAL',
  configSchema,
  defaultConfig: configSchema.parse({}),
  // Low on purpose. See the recall note above.
  defaultConfidenceThreshold: 0.45,
  defaultCooldownSeconds: 60,

  buildInferencePlan({ config, contextPrompt }): InferencePlan {
    const plan: InferencePlan = {
      stages: [
        {
          stage: 'STAGE_1_DETECT',
          capability: 'OBJECT_DETECTION',
          classes: ['person'],
          minConfidence: config.minDetectionConfidence,
        },
        {
          stage: 'STAGE_2_SPECIALIST',
          capability: 'POSE_ESTIMATION',
          minConfidence: config.minDetectionConfidence,
        },
      ],
    };
    if (config.useVlmContext && contextPrompt?.trim()) {
      plan.stages.push({
        stage: 'STAGE_3_VLM',
        capability: 'VISION_LANGUAGE',
        prompt: buildPrompt(contextPrompt),
        userContext: contextPrompt,
        maxFrames: 1,
        // Looser than the other presets: a fallen person's box overlaps a zone
        // differently from an upright one, and missing a real fall costs more than a
        // wasted VLM call.
        requireZoneOverlap: config.minZoneOverlap,
      });
    }
    return plan;
  },

  async interpret({ config, results, zones }) {
    const poses = results.poses ?? [];
    if (poses.length === 0) {
      return { matched: false, confidence: 0, summary: 'No person detected' };
    }

    // Restrict to zones, if any, using the pose bounding boxes.
    const asDetections = poses.map((p, i) => ({
      label: 'person',
      confidence: p.confidence,
      box: p.box,
      trackId: p.trackId ?? String(i),
    }));
    const inZone = matchDetectionsToZones(asDetections, zones, config.minZoneOverlap);
    if (inZone.length === 0) {
      return {
        matched: false,
        confidence: 0,
        summary: 'Person detected but outside the monitored zone',
      };
    }

    const allowedIds = new Set(inZone.map((m) => m.detection.trackId));
    const relevant = poses.filter((p, i) =>
      allowedIds.has(p.trackId ?? String(i)),
    );

    let best: { score: number; pose: Pose; signals: FallSignals } | null = null;
    for (const pose of relevant) {
      const signals = scoreFall(pose, config);
      if (!best || signals.score > best.score) {
        best = { score: signals.score, pose, signals };
      }
    }

    if (!best || best.score <= 0) {
      return { matched: false, confidence: 0, summary: 'Everyone upright' };
    }

    const geometric = clamp01(best.score * best.pose.confidence);
    const { confidence, rejected } = blendVlmVerdict(geometric, results.vlm);

    if (rejected) {
      return {
        matched: false,
        confidence,
        summary: results.vlm?.explanation ?? 'Excluded by your added context',
        evidence: { ...best.signals, geometric, vlm: results.vlm },
      };
    }

    const zoneName = inZone.find(
      (m) => m.detection.trackId === (best!.pose.trackId ?? ''),
    )?.zone?.name;

    return {
      matched: true,
      confidence,
      summary:
        results.vlm?.explanation ??
        `Person appears to be on the ground${zoneName ? ` in ${zoneName}` : ''}`,
      evidence: { ...best.signals, geometric },
    };
  },
};

interface FallSignals {
  score: number;
  torsoAngle: number | null;
  aspectRatio: number;
  verticalPosition: number;
  flatness: number | null;
  /** Which signals were actually available for this frame. */
  usedSignals: string[];
}

/**
 * Combine the three geometric signals into a 0..1 score.
 *
 * Weights are renormalised over whichever signals are available, so a frame with
 * unusable keypoints still produces a calibrated score from box geometry alone
 * rather than being silently penalised for missing data.
 */
function scoreFall(pose: Pose, config: Config): FallSignals {
  const width = pose.box.x2 - pose.box.x1;
  const height = pose.box.y2 - pose.box.y1;
  const aspectRatio = height <= 1e-6 ? 0 : width / height;
  const verticalPosition = pose.box.y2; // bottom edge, 0 = top of frame
  const torsoAngle = torsoAngleFromVertical(pose);
  const flatness = bodyFlatness(pose);

  const parts: { weight: number; value: number; name: string }[] = [];

  if (torsoAngle !== null) {
    // Ramps in from half the configured angle to the angle itself.
    const half = config.torsoAngleDegrees / 2;
    parts.push({
      weight: 0.45,
      value: clamp01((torsoAngle - half) / (config.torsoAngleDegrees - half)),
      name: 'torsoAngle',
    });
  }

  parts.push({
    weight: 0.3,
    value: clamp01((aspectRatio - 1) / (config.minAspectRatio - 1 || 0.2)),
    name: 'aspectRatio',
  });

  if (flatness !== null) {
    // >1 means the body spans wider than tall in keypoint space.
    parts.push({
      weight: 0.25,
      value: clamp01((flatness - 0.8) / 0.7),
      name: 'flatness',
    });
  }

  const totalWeight = parts.reduce((s, p) => s + p.weight, 0);
  const weighted =
    totalWeight === 0
      ? 0
      : parts.reduce((s, p) => s + p.weight * p.value, 0) / totalWeight;

  // Hard gate, not a weighted term: a body in the upper frame is almost never a
  // fall on this floor, and treating it as a soft signal produced false alarms
  // from reflections and upper-storey windows.
  const grounded = verticalPosition >= config.groundProximity;

  return {
    score: grounded ? weighted : 0,
    torsoAngle,
    aspectRatio: Number(aspectRatio.toFixed(3)),
    verticalPosition: Number(verticalPosition.toFixed(3)),
    flatness: flatness === null ? null : Number(flatness.toFixed(3)),
    usedSignals: parts.map((p) => p.name),
  };
}

function buildPrompt(context: string): string {
  return [
    'You are reviewing a still frame from a fixed camera. Pose analysis suggests a person may be lying on the ground.',
    '',
    'Distinguish a genuine fall or collapse from these normal situations:',
    '- kneeling, crouching, or squatting to work',
    '- sitting or lying down deliberately (resting, exercising)',
    '- bending over to pick something up',
    '',
    'The operator gave this additional instruction:',
    `"""${context.trim()}"""`,
    '',
    'When genuinely uncertain, prefer reporting a match — a missed fall is worse than a false alarm.',
    '',
    'Reply with JSON only: {"matches": boolean, "confidence": 0.0-1.0, "explanation": "one short sentence"}',
    'Write the explanation for the operator. Do not mention that you are a model.',
  ].join('\n');
}
