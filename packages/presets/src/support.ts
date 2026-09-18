import {
  boxOverlapRatio,
  groundAnchor,
  pointInPolygon,
  type Detection,
  type Keypoint,
  type Pose,
  type VlmVerdict,
  type ZoneRef,
} from '@visionpilot/shared';

/** A detection matched against the zones it falls inside. */
export interface ZoneMatch {
  detection: Detection;
  /** Null when the trigger has no zones (whole-frame evaluation). */
  zone: ZoneRef | null;
  overlap: number;
}

/**
 * Which detections count as "inside" a zone.
 *
 * Two tests, either sufficient:
 *  1. the ground anchor (bottom-centre) sits in the polygon — correct for an
 *     upright person, since that is roughly where they stand;
 *  2. enough of the box area overlaps — catches people who are prone, crouched,
 *     or partly occluded, where the anchor is unreliable.
 *
 * With no zones configured the whole frame is the zone.
 */
export function matchDetectionsToZones(
  detections: Detection[],
  zones: ZoneRef[],
  minOverlap: number,
): ZoneMatch[] {
  if (zones.length === 0) {
    return detections.map((detection) => ({
      detection,
      zone: null,
      overlap: 1,
    }));
  }

  const matches: ZoneMatch[] = [];
  for (const detection of detections) {
    const anchor = groundAnchor(detection.box);
    let best: ZoneMatch | null = null;

    for (const zone of zones) {
      const anchorInside = pointInPolygon(anchor, zone.polygon);
      const overlap = boxOverlapRatio(detection.box, zone.polygon);

      if (anchorInside || overlap >= minOverlap) {
        const score = anchorInside ? Math.max(overlap, minOverlap) : overlap;
        if (!best || score > best.overlap) {
          best = { detection, zone, overlap: score };
        }
      }
    }
    if (best) matches.push(best);
  }
  return matches;
}

export function filterByClass(
  detections: Detection[],
  classes: string[],
  minConfidence: number,
): Detection[] {
  const wanted = new Set(classes.map((c) => c.toLowerCase()));
  return detections.filter(
    (d) => wanted.has(d.label.toLowerCase()) && d.confidence >= minConfidence,
  );
}

/**
 * Fold a Stage 3 verdict into the geometric confidence.
 *
 * A VLM rejection is authoritative — that is the entire point of "Add Context":
 * the user told us this situation is not what they care about. A VLM confirmation
 * is treated as corroboration and weighted, not blindly trusted, so a confidently
 * wrong VLM cannot manufacture a high-confidence event on a weak detection.
 */
export function blendVlmVerdict(
  geometricConfidence: number,
  vlm: VlmVerdict | undefined,
): { confidence: number; rejected: boolean } {
  if (!vlm) return { confidence: geometricConfidence, rejected: false };
  if (!vlm.matches) {
    return { confidence: geometricConfidence * (1 - vlm.confidence), rejected: true };
  }
  return {
    confidence: 0.4 * geometricConfidence + 0.6 * vlm.confidence,
    rejected: false,
  };
}

/**
 * Stable per-subject key for cross-frame state.
 *
 * Prefers the tracker's id. When tracking is unavailable the fallback buckets the
 * ground anchor into a coarse spatial grid — adequate for dwell timing on a
 * stationary subject (which is what loitering *is*), but it will conflate two
 * people standing in the same cell. Noted as a known limitation; real tracking in
 * the inference worker is what fixes it.
 */
export function subjectKey(detection: Detection, gridCells = 12): string {
  if (detection.trackId) return `t:${detection.trackId}`;
  const anchor = groundAnchor(detection.box);
  const gx = Math.min(gridCells - 1, Math.floor(anchor.x * gridCells));
  const gy = Math.min(gridCells - 1, Math.floor(anchor.y * gridCells));
  return `g:${gx}:${gy}`;
}

// ---------------- pose helpers (COCO-17) ----------------

export function keypoint(pose: Pose, name: string): Keypoint | undefined {
  return pose.keypoints.find((k) => k.name === name);
}

function midpoint(a?: Keypoint, b?: Keypoint, minConfidence = 0.3) {
  const valid = [a, b].filter(
    (k): k is Keypoint => !!k && k.confidence >= minConfidence,
  );
  if (valid.length === 0) return null;
  return {
    x: valid.reduce((s, k) => s + k.x, 0) / valid.length,
    y: valid.reduce((s, k) => s + k.y, 0) / valid.length,
    confidence: valid.reduce((s, k) => s + k.confidence, 0) / valid.length,
  };
}

/**
 * Angle of the shoulders->hips vector away from vertical, in degrees.
 * 0 = fully upright, 90 = fully horizontal. Null when keypoints are too weak
 * to judge, so callers can fall back to box geometry instead of guessing.
 */
export function torsoAngleFromVertical(pose: Pose): number | null {
  const shoulders = midpoint(
    keypoint(pose, 'left_shoulder'),
    keypoint(pose, 'right_shoulder'),
  );
  const hips = midpoint(keypoint(pose, 'left_hip'), keypoint(pose, 'right_hip'));
  if (!shoulders || !hips) return null;

  const dx = hips.x - shoulders.x;
  const dy = hips.y - shoulders.y;
  if (Math.abs(dx) < 1e-6 && Math.abs(dy) < 1e-6) return null;

  // atan2(|dx|, |dy|): horizontal displacement dominating => closer to 90°.
  return (Math.atan2(Math.abs(dx), Math.abs(dy)) * 180) / Math.PI;
}

/**
 * Distinguishes lying down from kneeling/sitting.
 *
 * When someone kneels, hips drop but the torso stays broadly vertical and the
 * ankles stay below the hips. When someone is prone, the whole body collapses to a
 * similar vertical band. Comparing the body's vertical spread against its
 * horizontal spread separates the two without needing a temporal model.
 */
export function bodyFlatness(pose: Pose, minConfidence = 0.3): number | null {
  const pts = pose.keypoints.filter((k) => k.confidence >= minConfidence);
  if (pts.length < 5) return null;

  const xs = pts.map((p) => p.x);
  const ys = pts.map((p) => p.y);
  const width = Math.max(...xs) - Math.min(...xs);
  const height = Math.max(...ys) - Math.min(...ys);
  if (height <= 1e-6) return null;

  return width / height;
}

export function clamp01(value: number): number {
  return Math.min(1, Math.max(0, value));
}
