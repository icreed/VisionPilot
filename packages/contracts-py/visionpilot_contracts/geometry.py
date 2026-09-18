"""Geometry helpers, mirroring ``packages/shared/src/geometry.ts``.

These exist on the Python side for one narrowly-scoped purpose: applying the
*declarative* zone gate a preset can attach to an expensive stage
(``Stage3Request.requireZoneOverlap``). The worker performs the geometric test but
never decides what the result means — that judgement stays in the preset's
``interpret()`` in TypeScript.
"""

from __future__ import annotations

from .messages import Box, Point


def point_in_polygon(point: Point, polygon: list[Point]) -> bool:
    """Ray-casting test. Handles concave polygons, which real zones frequently are."""
    inside = False
    count = len(polygon)
    j = count - 1
    for i in range(count):
        a = polygon[i]
        b = polygon[j]
        if (a.y > point.y) != (b.y > point.y):
            # Guard against a horizontal edge producing a division by zero.
            if b.y != a.y:
                x_at_y = (b.x - a.x) * (point.y - a.y) / (b.y - a.y) + a.x
                if point.x < x_at_y:
                    inside = not inside
        j = i
    return inside


def ground_anchor(box: Box) -> Point:
    """Bottom-centre of the box.

    For an upright person this approximates where they are standing, which is what
    "inside the zone" should mean. A centroid makes someone leaning over a boundary
    read as inside while their feet are outside.
    """
    return Point(x=(box.x1 + box.x2) / 2, y=box.y2)


def box_overlap_ratio(box: Box, polygon: list[Point], steps: int = 6) -> float:
    """Fraction of the box inside the polygon, approximated on a grid.

    Cheaper and more robust than exact polygon clipping, and a coarse ratio is all the
    gate needs.
    """
    inside = 0
    total = 0
    width = box.x2 - box.x1
    height = box.y2 - box.y1

    for i in range(steps):
        for j in range(steps):
            sample = Point(
                x=min(1.0, max(0.0, box.x1 + width * (i + 0.5) / steps)),
                y=min(1.0, max(0.0, box.y1 + height * (j + 0.5) / steps)),
            )
            total += 1
            if point_in_polygon(sample, polygon):
                inside += 1

    return 0.0 if total == 0 else inside / total


def overlaps_any_zone(
    box: Box,
    zones: list,
    min_overlap: float,
) -> bool:
    """Does the box register against any zone?

    Two sufficient tests, matching ``matchDetectionsToZones`` in the preset support
    module: the ground anchor inside the polygon, or enough area overlap. The second
    catches subjects who are prone or partly occluded, where the anchor is unreliable —
    which matters precisely for the fall case.
    """
    if not zones:
        return True  # no zones configured means the whole frame is in scope

    anchor = ground_anchor(box)
    for zone in zones:
        polygon = zone.polygon
        if point_in_polygon(anchor, polygon):
            return True
        if box_overlap_ratio(box, polygon) >= min_overlap:
            return True
    return False
