import { z } from 'zod';
import { REDIS_KEYS, type InferencePlan } from '@visionpilot/shared';
import type { DetectorPreset } from '../types';
import {
  blendVlmVerdict,
  clamp01,
  filterByClass,
  matchDetectionsToZones,
  subjectKey,
} from '../support';

const configSchema = z.object({
  /** How long a subject must persist before this counts as loitering. */
  dwellSeconds: z.number().int().min(5).max(3600).default(45),
  classes: z.array(z.string()).min(1).default(['person']),
  minDetectionConfidence: z.number().min(0).max(1).default(0.4),
  minZoneOverlap: z.number().min(0).max(1).default(0.2),
  useVlmContext: z.boolean().default(true),
});

type Config = z.infer<typeof configSchema>;

/**
 * Dwell-time detection: presence alone is not interesting, *persistence* is.
 *
 * This is the first preset that needs memory across frames. Timers live in Redis
 * keyed by (trigger, subject) with a TTL slightly longer than the dwell window, so
 * a subject who leaves and returns later starts a fresh timer rather than
 * inheriting a stale one.
 */
export const loiteringPreset: DetectorPreset<Config> = {
  id: 'loitering',
  label: 'Loitering / lingering',
  description:
    'Alerts when someone stays in a zone longer than a dwell time you set. Good for entrances, ATMs, and restricted perimeters where brief passage is normal but lingering is not.',
  category: 'INTRUSION',
  capability: 'VISION_LANGUAGE',
  supportsContext: true,
  zoneRequirement: 'REQUIRED',
  configSchema,
  defaultConfig: configSchema.parse({}),
  defaultConfidenceThreshold: 0.55,
  defaultCooldownSeconds: 300,

  buildInferencePlan({ config, contextPrompt }): InferencePlan {
    const plan: InferencePlan = {
      stages: [
        {
          stage: 'STAGE_1_DETECT',
          capability: 'OBJECT_DETECTION',
          classes: config.classes,
          minConfidence: config.minDetectionConfidence,
        },
      ],
    };
    if (config.useVlmContext && contextPrompt?.trim()) {
      plan.stages.push({
        stage: 'STAGE_3_VLM',
        capability: 'VISION_LANGUAGE',
        prompt: buildPrompt(config, contextPrompt),
        userContext: contextPrompt,
        maxFrames: 1,
        requireZoneOverlap: config.minZoneOverlap,
      });
    }
    return plan;
  },

  async interpret({ config, results, zones, state, triggerId }) {
    const candidates = filterByClass(
      results.detections ?? [],
      config.classes,
      config.minDetectionConfidence,
    );
    const inZone = matchDetectionsToZones(candidates, zones, config.minZoneOverlap);

    if (inZone.length === 0) {
      return { matched: false, confidence: 0, summary: 'Zone clear' };
    }

    const nowMs = results.capturedAtMs;
    // Outlive the dwell window so a brief occlusion does not reset the timer,
    // but expire soon enough that a later visit is counted separately.
    const ttl = config.dwellSeconds * 3;

    let longestDwellMs = 0;
    let longest = inZone[0]!;

    for (const match of inZone) {
      const key = REDIS_KEYS.dwell(triggerId, subjectKey(match.detection));
      const existing = await state.get(key);

      if (existing === null) {
        await state.set(key, String(nowMs), ttl);
        continue;
      }

      const firstSeenMs = Number.parseInt(existing, 10);
      if (Number.isNaN(firstSeenMs)) {
        await state.set(key, String(nowMs), ttl);
        continue;
      }

      // Refresh the TTL so a continuously present subject never expires mid-dwell.
      await state.set(key, existing, ttl);

      const dwellMs = nowMs - firstSeenMs;
      if (dwellMs > longestDwellMs) {
        longestDwellMs = dwellMs;
        longest = match;
      }
    }

    const dwellSeconds = Math.floor(longestDwellMs / 1000);
    const requiredMs = config.dwellSeconds * 1000;

    if (longestDwellMs < requiredMs) {
      return {
        matched: false,
        confidence: 0,
        summary: `Subject present for ${dwellSeconds}s of ${config.dwellSeconds}s`,
        // Someone is standing there — sample faster so the dwell measurement is
        // tight rather than quantised to the 3fps baseline.
        requestBurst: true,
        evidence: { dwellSeconds, requiredSeconds: config.dwellSeconds },
      };
    }

    // Confidence grows with overshoot: 2x the dwell time is far less ambiguous
    // than just crossing the line.
    const overshoot = clamp01((longestDwellMs - requiredMs) / requiredMs);
    const geometric = clamp01(
      longest.detection.confidence * (0.8 + 0.2 * overshoot),
    );

    const { confidence, rejected } = blendVlmVerdict(geometric, results.vlm);

    if (rejected) {
      return {
        matched: false,
        confidence,
        summary: results.vlm?.explanation ?? 'Excluded by your added context',
        evidence: { dwellSeconds, geometric, vlm: results.vlm },
      };
    }

    const where = longest.zone ? ` in ${longest.zone.name}` : '';
    return {
      matched: true,
      confidence,
      summary:
        results.vlm?.explanation ??
        `${cap(longest.detection.label)} lingering${where} for ${dwellSeconds}s`,
      evidence: {
        dwellSeconds,
        requiredSeconds: config.dwellSeconds,
        geometric,
        zoneId: longest.zone?.id,
        subjectCount: inZone.length,
      },
    };
  },
};

function buildPrompt(config: Config, context: string): string {
  return [
    'You are reviewing a still frame from a fixed security camera.',
    `A ${config.classes.join(' or ')} has remained inside the monitored zone for at least ${config.dwellSeconds} seconds.`,
    '',
    'The operator gave this additional instruction about what they care about:',
    `"""${context.trim()}"""`,
    '',
    'Decide whether this lingering is something the operator would want to be alerted about.',
    'If the operator described an exception and this frame fits it, it is NOT a match.',
    '',
    'Reply with JSON only: {"matches": boolean, "confidence": 0.0-1.0, "explanation": "one short sentence"}',
    'Write the explanation for the operator. Do not mention that you are a model.',
  ].join('\n');
}

function cap(s: string): string {
  return s.charAt(0).toUpperCase() + s.slice(1);
}
