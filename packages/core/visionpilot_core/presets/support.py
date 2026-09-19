"""Shared preset helpers: zone matching, verdict blending, pose analysis."""

from __future__ import annotations

import math
from dataclasses import dataclass

from ..contracts import Detection, Keypoint, Pose, VlmVerdict, ZoneRef
from ..geometry import box_overlap_ratio, ground_anchor, point_in_polygon


@dataclass(slots=True)
class ZoneMatch:
    detection: Detection
    #: None when the trigger has no zones (whole-frame evaluation).
    zone: ZoneRef | None
    overlap: float


def match_detections_to_zones(
    detections: list[Detection],
    zones: list[ZoneRef],
    min_overlap: float,
) -> list[ZoneMatch]:
    """Which detections count as inside a zone.

    Two tests, either sufficient:

    1. the ground anchor sits in the polygon — correct for an upright person, since that is
       roughly where they stand;
    2. enough of the box area overlaps — catches people who are prone, crouched, or partly
       occluded, where the anchor is unreliable.

    With no zones configured the whole frame is the zone.
    """
    if not zones:
        return [ZoneMatch(detection=d, zone=None, overlap=1.0) for d in detections]

    matches: list[ZoneMatch] = []
    for detection in detections:
        anchor = ground_anchor(detection.box)
        best: ZoneMatch | None = None

        for zone in zones:
            anchor_inside = point_in_polygon(anchor, zone.polygon)
            overlap = box_overlap_ratio(detection.box, zone.polygon)

            if anchor_inside or overlap >= min_overlap:
                score = max(overlap, min_overlap) if anchor_inside else overlap
                if best is None or score > best.overlap:
                    best = ZoneMatch(detection=detection, zone=zone, overlap=score)

        if best is not None:
            matches.append(best)

    return matches


def filter_by_class(
    detections: list[Detection],
    classes: list[str],
    min_confidence: float,
) -> list[Detection]:
    wanted = {c.lower() for c in classes}
    return [d for d in detections if d.label.lower() in wanted and d.confidence >= min_confidence]


def blend_vlm_verdict(
    geometric_confidence: float,
    vlm: VlmVerdict | None,
) -> tuple[float, bool]:
    """Fold a Stage 3 verdict into the geometric confidence.

    Returns ``(confidence, rejected)``.

    A VLM rejection is authoritative — that is the entire point of "Add Context": the user
    told us this situation is not what they care about. A confirmation is treated as
    corroboration and weighted, not blindly trusted, so a confidently wrong VLM cannot
    manufacture a high-confidence event out of a weak detection.
    """
    if vlm is None:
        return geometric_confidence, False
    if not vlm.matches:
        return geometric_confidence * (1 - vlm.confidence), True
    return 0.4 * geometric_confidence + 0.6 * vlm.confidence, False


def subject_key(detection: Detection, grid_cells: int = 12) -> str:
    """Stable per-subject key for cross-frame state.

    Prefers the tracker's id. The fallback buckets the ground anchor into a coarse spatial
    grid, which is adequate for timing a stationary subject (which is what loitering *is*)
    but will conflate two people standing in the same cell. A known limitation; real
    tracking in the inference worker is what fixes it.
    """
    if detection.track_id:
        return f"t:{detection.track_id}"
    anchor = ground_anchor(detection.box)
    gx = min(grid_cells - 1, int(anchor.x * grid_cells))
    gy = min(grid_cells - 1, int(anchor.y * grid_cells))
    return f"g:{gx}:{gy}"


# ---------------------------------------------------------------- pose (COCO-17)


def _midpoint(
    a: Keypoint | None,
    b: Keypoint | None,
    min_confidence: float = 0.3,
) -> tuple[float, float] | None:
    valid = [k for k in (a, b) if k is not None and k.confidence >= min_confidence]
    if not valid:
        return None
    return (
        sum(k.x for k in valid) / len(valid),
        sum(k.y for k in valid) / len(valid),
    )


def torso_angle_from_vertical(pose: Pose) -> float | None:
    """Angle of the shoulders->hips vector away from vertical, in degrees.

    0 is fully upright, 90 fully horizontal. Returns None when keypoints are too weak to
    judge, so callers can fall back to box geometry instead of acting on a guess.
    """
    shoulders = _midpoint(pose.keypoint("left_shoulder"), pose.keypoint("right_shoulder"))
    hips = _midpoint(pose.keypoint("left_hip"), pose.keypoint("right_hip"))
    if shoulders is None or hips is None:
        return None

    dx = hips[0] - shoulders[0]
    dy = hips[1] - shoulders[1]
    if abs(dx) < 1e-6 and abs(dy) < 1e-6:
        return None

    # Horizontal displacement dominating pushes the angle toward 90.
    return math.degrees(math.atan2(abs(dx), abs(dy)))


def body_flatness(pose: Pose, min_confidence: float = 0.3) -> float | None:
    """Distinguishes lying down from kneeling or sitting.

    When someone kneels, the hips drop but the torso stays broadly vertical. When someone is
    prone, the whole body collapses into a similar vertical band. Comparing horizontal
    spread against vertical spread separates the two without needing a temporal model.
    """
    points = [k for k in pose.keypoints if k.confidence >= min_confidence]
    if len(points) < 5:
        return None

    xs = [p.x for p in points]
    ys = [p.y for p in points]
    height = max(ys) - min(ys)
    if height <= 1e-6:
        return None

    return (max(xs) - min(xs)) / height


def capitalise(value: str) -> str:
    return value[:1].upper() + value[1:] if value else value
