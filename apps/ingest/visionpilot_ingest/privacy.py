"""Privacy masks applied to a frame before anything else sees it (P5-24).

Called first in ``SourceWorker._on_frame``: motion, tamper checks, the VLM, and the stored JPEG
all get the masked image, so a hidden region never leaves this process. Polygons are in
normalised 0..1 coordinates (the connector's mask file uses the same space). Modes: ``black``
fills the polygon, ``blur`` replaces it with a heavy Gaussian blur of itself.

Fail closed: the caller drops the frame when masking raises.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import cv2
import numpy as np
from visionpilot_core import PrivacyMaskRef

#: Blur strength relative to the frame's short side. Strong enough that text and faces are not
#: recoverable by sharpening.
BLUR_FRACTION = 0.08


def _points(mask: PrivacyMaskRef, width: int, height: int) -> np.ndarray:
    return np.array(
        [
            [
                round(min(max(p.x, 0.0), 1.0) * (width - 1)),
                round(min(max(p.y, 0.0), 1.0) * (height - 1)),
            ]
            for p in mask.polygon
        ],
        dtype=np.int32,
    )


def apply_masks(image: np.ndarray, masks: Sequence[PrivacyMaskRef]) -> np.ndarray:
    """Return ``image`` with every mask applied. The input array is modified in place."""
    if not masks:
        return image
    height, width = image.shape[:2]
    blurred: Any = None
    for mask in masks:
        points = _points(mask, width, height)
        if mask.mode == "blur":
            if blurred is None:
                kernel = max(3, int(min(width, height) * BLUR_FRACTION) | 1)
                blurred = cv2.GaussianBlur(image.copy(), (kernel, kernel), 0)
                # Blur the blurred copy again so overlapping masks stay unrecoverable.
                blurred = cv2.GaussianBlur(blurred, (kernel, kernel), 0)
            region = np.zeros((height, width), dtype=np.uint8)
            cv2.fillPoly(region, [points], 255)
            image[region == 255] = blurred[region == 255]
        else:
            cv2.fillPoly(image, [points], (0, 0, 0))
    return image


def mask_jpeg(
    frame_bytes: bytes, image: np.ndarray, masks: Sequence[PrivacyMaskRef], quality: int
) -> bytes:
    """Re-encode a masked image. ``frame_bytes`` is returned untouched when there are no masks."""
    if not masks:
        return frame_bytes
    ok, encoded = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, quality])
    if not ok:
        raise ValueError("could not re-encode masked frame")
    return bytes(encoded.tobytes())
