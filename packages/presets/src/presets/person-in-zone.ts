import { z } from 'zod';
import type { InferencePlan } from '@visionpilot/shared';
import type { DetectorPreset } from '../types';
import {
  blendVlmVerdict,
  clamp01,
  filterByClass,
  matchDetectionsToZones,
} from '../support';

const configSchema = z.object({
  /** COCO classes that count. Vehicles and animals are common additions. */
  classes: z.array(z.string()).min(1).default(['person']),
  /** Stage 1 floor. Below this a detection is not considered at all. */
  minDetectionConfidence: z.number().min(0).max(1).default(0.4),
  /** Fraction of the box that must fall inside the zone. */
  minZoneOverlap: z.number().min(0).max(1).default(0.2),
  /** Escalate to Stage 3 so the "Add Context" text is actually applied. */
  useVlmContext: z.boolean().default(true),
});

type Config = z.infer<typeof configSchema>;

/**
 * The workhorse preset: something entered somewhere it should not be.
 *
 * Almost always paired with a schedule — "person in the yard" is noise at midday
 * and an incident at 3am.
 */
export const personInZonePreset: DetectorPreset<Config> = {
  id: 'person_in_zone',
  label: 'Person or vehicle in a zone',
  description:
    'Alerts when a person (or another selected class) enters a zone you draw on the camera view. Pair it with a schedule for after-hours monitoring.',
  category: 'INTRUSION',
  capability: 'VISION_LANGUAGE',
  supportsContext: true,
  zoneRequirement: 'OPTIONAL',
  configSchema,
  defaultConfig: configSchema.parse({}),
  defaultConfidenceThreshold: 0.6,
  defaultCooldownSeconds: 180,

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

    // Stage 3 runs only when the user actually supplied context. Without it the
    // geometry alone is the answer, and a VLM call would be pure cost.
    if (config.useVlmContext && contextPrompt?.trim()) {
      plan.stages.push({
        stage: 'STAGE_3_VLM',
        capability: 'VISION_LANGUAGE',
        prompt: buildPrompt(config, contextPrompt),
        userContext: contextPrompt,
        maxFrames: 1,
        // Don't pay for a VLM call on someone walking past outside the zone.
        requireZoneOverlap: config.minZoneOverlap,
      });
    }
    return plan;
  },

  async interpret({ config, results, zones }) {
    const candidates = filterByClass(
      results.detections ?? [],
      config.classes,
      config.minDetectionConfidence,
    );

    if (candidates.length === 0) {
      return { matched: false, confidence: 0, summary: 'No subject detected' };
    }

    const inZone = matchDetectionsToZones(
      candidates,
      zones,
      config.minZoneOverlap,
    );

    if (inZone.length === 0) {
      return {
        matched: false,
        confidence: 0,
        summary: 'Subject detected but outside the monitored zone',
      };
    }

    // Strongest detection drives confidence; a crowd should not dilute a clear hit.
    const strongest = inZone.reduce((a, b) =>
      b.detection.confidence > a.detection.confidence ? b : a,
    );

    // Deep overlap is mild corroboration that this is a genuine entry rather than
    // something clipping the zone edge.
    const geometric = clamp01(
      strongest.detection.confidence * (0.85 + 0.15 * strongest.overlap),
    );

    const { confidence, rejected } = blendVlmVerdict(geometric, results.vlm);

    if (rejected) {
      return {
        matched: false,
        confidence,
        summary: results.vlm?.explanation ?? 'Excluded by your added context',
        evidence: { geometric, zoneId: strongest.zone?.id, vlm: results.vlm },
      };
    }

    const label = strongest.detection.label;
    const where = strongest.zone ? ` in ${strongest.zone.name}` : '';
    const others =
      inZone.length > 1 ? ` (${inZone.length} subjects in view)` : '';

    return {
      matched: true,
      confidence,
      summary:
        results.vlm?.explanation ??
        `${cap(label)} detected${where}${others}`,
      evidence: {
        geometric,
        zoneId: strongest.zone?.id,
        overlap: strongest.overlap,
        subjectCount: inZone.length,
        boxes: inZone.map((m) => m.detection.box),
      },
    };
  },
};

function buildPrompt(config: Config, context: string): string {
  return [
    'You are reviewing a single still frame from a fixed security camera.',
    `A ${config.classes.join(' or ')} has been detected inside the monitored zone.`,
    '',
    'The operator gave this additional instruction about what they care about:',
    `"""${context.trim()}"""`,
    '',
    'Decide whether this frame is a genuine match the operator would want to be alerted about.',
    'If the operator described an exception and this frame fits that exception, it is NOT a match.',
    '',
    'Reply with JSON only: {"matches": boolean, "confidence": 0.0-1.0, "explanation": "one short sentence"}',
    'Write the explanation for the operator. Do not mention that you are a model.',
  ].join('\n');
}

function cap(s: string): string {
  return s.charAt(0).toUpperCase() + s.slice(1);
}
