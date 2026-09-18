import { z } from 'zod';

/** Normalised frame coordinate. 0..1 so zones survive a resolution change. */
export const pointSchema = z.object({
  x: z.number().min(0).max(1),
  y: z.number().min(0).max(1),
});
export type Point = z.infer<typeof pointSchema>;

export const polygonSchema = z
  .array(pointSchema)
  .min(3, 'A zone needs at least 3 points');
export type Polygon = z.infer<typeof polygonSchema>;

/** Axis-aligned box in normalised coordinates. */
export const boxSchema = z.object({
  x1: z.number(),
  y1: z.number(),
  x2: z.number(),
  y2: z.number(),
});
export type Box = z.infer<typeof boxSchema>;

/**
 * Ray-casting point-in-polygon. Handles concave polygons, which matters because
 * real zones are drawn around awkward shapes like an L-shaped loading bay.
 */
export function pointInPolygon(point: Point, polygon: Polygon): boolean {
  let inside = false;
  for (let i = 0, j = polygon.length - 1; i < polygon.length; j = i++) {
    const a = polygon[i]!;
    const b = polygon[j]!;
    const intersects =
      a.y > point.y !== b.y > point.y &&
      point.x < ((b.x - a.x) * (point.y - a.y)) / (b.y - a.y) + a.x;
    if (intersects) inside = !inside;
  }
  return inside;
}

/**
 * Reference point for deciding whether a detection is "in" a zone.
 *
 * Deliberately the bottom-centre of the box, not the centroid: for an upright
 * person that approximates where they are standing. Using the centroid makes
 * someone leaning over a boundary read as inside when their feet are outside.
 */
export function groundAnchor(box: Box): Point {
  return { x: (box.x1 + box.x2) / 2, y: box.y2 };
}

export function boxCenter(box: Box): Point {
  return { x: (box.x1 + box.x2) / 2, y: (box.y1 + box.y2) / 2 };
}

export function boxArea(box: Box): number {
  return Math.max(0, box.x2 - box.x1) * Math.max(0, box.y2 - box.y1);
}

/** Intersection-over-union, used for frame-to-frame track association. */
export function iou(a: Box, b: Box): number {
  const ix = Math.max(0, Math.min(a.x2, b.x2) - Math.max(a.x1, b.x1));
  const iy = Math.max(0, Math.min(a.y2, b.y2) - Math.max(a.y1, b.y1));
  const intersection = ix * iy;
  const union = boxArea(a) + boxArea(b) - intersection;
  return union <= 0 ? 0 : intersection / union;
}

/**
 * Fraction of a box that falls inside a polygon, approximated by sampling a grid.
 * Cheaper and more robust than exact polygon clipping, and the presets only need
 * a coarse overlap ratio.
 */
export function boxOverlapRatio(box: Box, polygon: Polygon, steps = 6): number {
  let inside = 0;
  let total = 0;
  for (let i = 0; i < steps; i++) {
    for (let j = 0; j < steps; j++) {
      const p: Point = {
        x: box.x1 + ((box.x2 - box.x1) * (i + 0.5)) / steps,
        y: box.y1 + ((box.y2 - box.y1) * (j + 0.5)) / steps,
      };
      total++;
      if (pointInPolygon(p, polygon)) inside++;
    }
  }
  return total === 0 ? 0 : inside / total;
}

/** Convert pixel coordinates from a model output into normalised space. */
export function normaliseBox(
  box: { x1: number; y1: number; x2: number; y2: number },
  frameWidth: number,
  frameHeight: number,
): Box {
  return {
    x1: box.x1 / frameWidth,
    y1: box.y1 / frameHeight,
    x2: box.x2 / frameWidth,
    y2: box.y2 / frameHeight,
  };
}
