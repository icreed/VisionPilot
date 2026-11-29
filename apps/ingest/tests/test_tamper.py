"""Tamper detectors on synthetic frames. No camera, no OpenCV, no ffmpeg."""

from __future__ import annotations

import numpy as np

from visionpilot_ingest.tamper import (
    TamperMonitor,
    detect_blocked_lens,
    detect_moved,
    estimate_shift,
    find_keypoints,
    sharpness,
)

H, W = 120, 160


def scene(seed: int = 1) -> np.ndarray:
    """Textured scene: smooth noise plus bright rectangles, so corners exist everywhere."""
    rng = np.random.default_rng(seed)
    base = rng.normal(110, 12, (H, W)).astype(np.float32)
    # Blur the noise a little so it is texture, not per-pixel static.
    k = np.ones(3, dtype=np.float32) / 3
    base = np.apply_along_axis(lambda r: np.convolve(r, k, mode="same"), 1, base)
    for _ in range(40):
        y, x = int(rng.integers(5, H - 20)), int(rng.integers(5, W - 25))
        h, w = int(rng.integers(6, 16)), int(rng.integers(6, 22))
        base[y : y + h, x : x + w] += float(rng.choice([-60, 60]))
    return np.clip(base, 0, 255).astype(np.uint8)


def shifted(img: np.ndarray, dy: int, dx: int) -> np.ndarray:
    return np.roll(np.roll(img, dy, axis=0), dx, axis=1)


class TestBlockedLens:
    def test_normal_scene_is_clean(self) -> None:
        assert detect_blocked_lens(scene()) is None

    def test_uniform_frame(self) -> None:
        finding = detect_blocked_lens(np.full((H, W), 130, dtype=np.uint8))
        assert finding is not None and finding.reason == "uniform"
        assert finding.kind == "BLOCKED_LENS"

    def test_all_dark_with_faint_noise(self) -> None:
        rng = np.random.default_rng(3)
        dark = rng.integers(0, 12, (H, W)).astype(np.uint8)
        finding = detect_blocked_lens(dark)
        assert finding is not None and finding.reason in ("dark", "uniform")

    def test_dark_but_textured_night_scene_is_not_blocked(self) -> None:
        night = (scene().astype(np.float32) * 0.12).astype(np.uint8)
        assert float(night.mean()) < 20
        # Texture survives, so this must not be reported as a covered lens.
        assert float(night.std()) >= 4
        finding = detect_blocked_lens(night)
        assert finding is None or finding.reason != "uniform"

    def test_variance_loss_against_baseline(self) -> None:
        sharp = scene()
        base = sharpness(sharp)
        k = np.ones(9, dtype=np.float32) / 9
        blurred = sharp.astype(np.float32)
        for _ in range(3):
            blurred = np.apply_along_axis(lambda r: np.convolve(r, k, mode="same"), 1, blurred)
            blurred = np.apply_along_axis(lambda r: np.convolve(r, k, mode="same"), 0, blurred)
        # Keep contrast so only detail, not overall variance, is lost.
        blurred = np.clip((blurred - blurred.mean()) * 6 + blurred.mean(), 0, 255).astype(np.uint8)
        finding = detect_blocked_lens(blurred, baseline_sharpness=base)
        assert finding is not None and finding.reason == "variance_loss"
        assert detect_blocked_lens(sharp, baseline_sharpness=base) is None


class TestMovedCamera:
    def test_keypoints_found_and_spread(self) -> None:
        points = find_keypoints(scene())
        assert len(points) >= 8
        assert len({(p.y // 30, p.x // 40) for p in points}) >= 6

    def test_same_view_is_not_moved(self) -> None:
        ref = scene()
        estimate = estimate_shift(ref, ref, find_keypoints(ref))
        assert estimate.matched_fraction > 0.9
        assert estimate.magnitude == 0
        assert detect_moved(estimate) is None

    def test_small_noise_is_not_moved(self) -> None:
        ref = scene()
        rng = np.random.default_rng(9)
        noisy = np.clip(ref.astype(np.int16) + rng.integers(-3, 4, ref.shape), 0, 255).astype(
            np.uint8
        )
        assert detect_moved(estimate_shift(ref, noisy, find_keypoints(ref))) is None

    def test_shifted_view_is_detected(self) -> None:
        ref = scene()
        cur = shifted(ref, 5, 7)
        estimate = estimate_shift(ref, cur, find_keypoints(ref))
        assert abs(estimate.dx - 7) <= 1 and abs(estimate.dy - 5) <= 1
        finding = detect_moved(estimate)
        assert finding is not None and finding.kind == "MOVED" and finding.reason == "shift"

    def test_unrelated_view_is_no_match(self) -> None:
        ref = scene(1)
        finding = detect_moved(estimate_shift(ref, scene(2), find_keypoints(ref)))
        assert finding is not None and finding.reason == "no_match"

    def test_too_few_keypoints_gives_no_verdict(self) -> None:
        flat = np.full((H, W), 100, dtype=np.uint8)
        assert find_keypoints(flat) == []
        assert detect_moved(estimate_shift(flat, flat, [])) is None


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class TestMonitor:
    def _monitor(self, clock: Clock) -> TamperMonitor:
        return TamperMonitor(interval=1.0, confirm_seconds=10.0, clock=clock)

    def test_finding_needs_confirmation_window(self) -> None:
        clock = Clock()
        mon = self._monitor(clock)
        ref = scene()
        for _ in range(3):
            assert mon.observe(ref) == []
            clock.now += 1
        covered = np.full((H, W), 5, dtype=np.uint8)
        assert mon.observe(covered) == []  # first sighting, not yet confirmed
        clock.now += 5
        assert mon.observe(covered) == []
        clock.now += 6
        found = mon.observe(covered)
        assert [f.kind for f in found] == ["BLOCKED_LENS"]

    def test_clears_when_view_returns(self) -> None:
        clock = Clock()
        mon = self._monitor(clock)
        ref = scene()
        mon.observe(ref)
        covered = np.full((H, W), 5, dtype=np.uint8)
        for _ in range(13):
            clock.now += 1
            mon.observe(covered)
        assert mon.observe(covered)
        clock.now += 1
        assert mon.observe(ref) == []

    def test_moved_camera_confirmed_after_window(self) -> None:
        clock = Clock()
        mon = self._monitor(clock)
        ref = scene()
        for _ in range(3):
            mon.observe(ref)
            clock.now += 1
        moved = shifted(ref, 6, 8)
        result = []
        for _ in range(14):
            clock.now += 1
            result = mon.observe(moved)
        assert [f.kind for f in result] == ["MOVED"]

    def test_samples_at_most_once_per_interval(self) -> None:
        clock = Clock()
        mon = self._monitor(clock)
        mon.observe(scene())
        covered = np.full((H, W), 5, dtype=np.uint8)
        clock.now += 0.2
        mon.observe(covered)  # skipped, inside the interval
        assert mon._first_seen == {}
