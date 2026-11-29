"""Privacy masks on synthetic frames. numpy and OpenCV only; no camera, no ffmpeg."""

from __future__ import annotations

import cv2
import numpy as np
import pytest
from visionpilot_core import PrivacyMaskRef

from visionpilot_ingest.privacy import apply_masks, mask_jpeg

H, W = 120, 160


def noisy() -> np.ndarray:
    rng = np.random.default_rng(7)
    return rng.integers(30, 255, size=(H, W, 3), dtype=np.uint8)


def ref(mode: str, x1=0.25, y1=0.25, x2=0.75, y2=0.75) -> PrivacyMaskRef:
    return PrivacyMaskRef.model_validate(
        {
            "mode": mode,
            "polygon": [
                {"x": x1, "y": y1},
                {"x": x2, "y": y1},
                {"x": x2, "y": y2},
                {"x": x1, "y": y2},
            ],
        }
    )


def test_black_fills_inside_and_leaves_outside() -> None:
    original = noisy()
    out = apply_masks(original.copy(), [ref("black")])
    inside = out[40:80, 50:110]
    assert inside.max() == 0
    assert np.array_equal(out[:20], original[:20])
    assert np.array_equal(out[:, :30], original[:, :30])


def test_blur_destroys_detail_but_keeps_area_visible() -> None:
    original = noisy()
    out = apply_masks(original.copy(), [ref("blur")])
    inside_before = original[40:80, 50:110].astype(float)
    inside_after = out[40:80, 50:110].astype(float)
    assert inside_after.std() < inside_before.std() * 0.3
    assert inside_after.mean() > 20  # not black
    assert np.array_equal(out[:20], original[:20])


def test_masked_pixels_do_not_survive_jpeg_roundtrip() -> None:
    original = noisy()
    image = apply_masks(original.copy(), [ref("black")])
    jpeg = mask_jpeg(b"original-bytes", image, [ref("black")], 90)
    decoded = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
    assert decoded is not None
    assert decoded[45:75, 55:105].max() < 10
    # Unmasked content is still there.
    assert decoded[:20].mean() > 50


def test_no_masks_is_a_pass_through() -> None:
    original = noisy()
    assert apply_masks(original, []) is original
    assert mask_jpeg(b"raw", original, [], 90) == b"raw"


def test_mask_polygon_needs_three_points() -> None:
    with pytest.raises(ValueError):
        PrivacyMaskRef.model_validate({"polygon": [{"x": 0, "y": 0}, {"x": 1, "y": 1}]})


def test_overlapping_masks_and_edges() -> None:
    original = noisy()
    out = apply_masks(original.copy(), [ref("blur", 0, 0, 1, 1), ref("black", 0.9, 0.9, 1, 1)])
    assert out[-1, -1].max() == 0
    assert out.shape == original.shape
