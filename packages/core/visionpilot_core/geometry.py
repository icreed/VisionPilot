"""Zone geometry.

Used by the presets to decide whether a detection counts as "inside" a zone, and by the
inference worker to evaluate a plan's declarative cost gate. One implementation now — this
was previously duplicated across ``geometry.ts`` and ``geometry.py``.
"""

from __future__ import annotations

from .contracts import Box, Point, ZoneRef


def point_in_polygon(point: Point, polygon: list[Point]) -> bool:
    """Ray-casting test.

    Handles concave polygons, which matters because real zones get drawn around awkward
    shapes like an L-shaped loading bay.
    """
    inside = False
    count = len(polygon)
    j = count - 1
    for i in range(count):
        a, b = polygon[i], polygon[j]
        if (a.y > point.y) != (b.y > point.y):
            # Guard against a horizontal edge dividing by zero.
            if b.y != a.y:
                x_at_y = (b.x - a.x) * (point.y - a.y) / (b.y - a.y) + a.x
                if point.x < x_at_y:
                    inside = not inside
        j = i
    return inside


def ground_anchor(box: Box) -> Point:
    """Bottom-centre of the box.

    For an upright person this approximates where they are standing, which is what "inside
    the zone" should mean. A centroid makes someone leaning over a boundary read as inside
    while their feet are still outside.
    """
    return Point(x=(box.x1 + box.x2) / 2, y=box.y2)


def box_center(box: Box) -> Point:
    return Point(x=(box.x1 + box.x2) / 2, y=(box.y1 + box.y2) / 2)


def iou(a: Box, b: Box) -> float:
    """Intersection-over-union, for frame-to-frame track association."""
    ix = max(0.0, min(a.x2, b.x2) - max(a.x1, b.x1))
    iy = max(0.0, min(a.y2, b.y2) - max(a.y1, b.y1))
    intersection = ix * iy
    union = a.area + b.area - intersection
    return 0.0 if union <= 0 else intersection / union


def box_overlap_ratio(box: Box, polygon: list[Point], steps: int = 6) -> float:
    """Fraction of the box inside the polygon, approximated on a grid.

    Cheaper and far more robust than exact polygon clipping, and a coarse ratio is all any
    caller needs.
    """
    inside = 0
    total = 0
    for i in range(steps):
        for j in range(steps):
            sample = Point(
                x=min(1.0, max(0.0, box.x1 + box.width * (i + 0.5) / steps)),
                y=min(1.0, max(0.0, box.y1 + box.height * (j + 0.5) / steps)),
            )
            total += 1
            if point_in_polygon(sample, polygon):
                inside += 1
    return 0.0 if total == 0 else inside / total


def overlaps_any_zone(
    box: Box,
    zones: list[ZoneRef],
    min_overlap: float,
) -> bool:
    """Does the box register against any zone?

    Two sufficient tests: the ground anchor inside the polygon, or enough area overlap. The
    second catches subjects who are prone or partly occluded, where the anchor is
    unreliable — which is exactly the fall-detection case.

    No zones configured means the whole frame is in scope.
    """
    if not zones:
        return True

    anchor = ground_anchor(box)
    for zone in zones:
        if point_in_polygon(anchor, zone.polygon):
            return True
        if box_overlap_ratio(box, zone.polygon) >= min_overlap:
            return True
    return False


def clamp01(value: float) -> float:
    return min(1.0, max(0.0, value))
