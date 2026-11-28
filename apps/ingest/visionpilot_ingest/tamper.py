"""Camera tamper detection on small grayscale frames.

Two families, both pure numpy so they run in tests on synthetic images:

* **Blocked lens.** The picture lost its content: uniform (a cover or paint), all dark with no
  texture (a hand or tape over the lens at any time of day), or a sharp loss of detail
  against the camera's own recent baseline (a blur film, a spider web, a defocus).
* **Moved camera.** Corner-like keypoints are picked in a reference frame and each is searched
  for in the current frame with normalised cross-correlation. A consistent displacement of the
  matched points means the view shifted. When most points cannot be found at all, the view
  changed too much to match (a large turn).

The thresholds are first guesses chosen for 8 bit images downscaled to about 160 pixels wide.
They have only been exercised on synthetic frames. Tuning against real cameras (night mode,
infrared cut switching, auto exposure, wind) is listed in docs/VERIFICATION.md.

Findings are only reported after they hold for ``confirm_seconds``, which absorbs a person
walking past the lens or a passing headlight.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

# --------------------------------------------------------------------------- blocked lens

DARK_MEAN = 20.0
DARK_STD = 8.0
UNIFORM_STD = 4.0
#: Sharpness below this fraction of the healthy baseline counts as loss of detail.
SHARPNESS_RATIO = 0.2
#: Ignore the baseline test for a baseline too flat to compare against.
MIN_BASELINE_SHARPNESS = 20.0


def sharpness(gray: np.ndarray) -> float:
    """Variance of a 4 neighbour Laplacian. Zero for a flat image, large for fine detail."""
    g = gray.astype(np.float32)
    if g.shape[0] < 3 or g.shape[1] < 3:
        return 0.0
    lap = g[:-2, 1:-1] + g[2:, 1:-1] + g[1:-1, :-2] + g[1:-1, 2:] - 4.0 * g[1:-1, 1:-1]
    return float(lap.var())


@dataclass(frozen=True, slots=True)
class Finding:
    kind: str  # BLOCKED_LENS or MOVED
    reason: str
    metrics: dict[str, float] = field(default_factory=dict)


def detect_blocked_lens(
    gray: np.ndarray, baseline_sharpness: float | None = None
) -> Finding | None:
    """Return a finding when ``gray`` looks like a covered lens, else ``None``."""
    mean = float(gray.mean())
    std = float(gray.std())
    sharp = sharpness(gray)
    metrics = {"mean": round(mean, 2), "std": round(std, 2), "sharpness": round(sharp, 2)}
    if std < UNIFORM_STD:
        return Finding("BLOCKED_LENS", "uniform", metrics)
    if mean < DARK_MEAN and std < DARK_STD:
        return Finding("BLOCKED_LENS", "dark", metrics)
    if (
        baseline_sharpness is not None
        and baseline_sharpness >= MIN_BASELINE_SHARPNESS
        and sharp < baseline_sharpness * SHARPNESS_RATIO
    ):
        metrics["baseline_sharpness"] = round(baseline_sharpness, 2)
        return Finding("BLOCKED_LENS", "variance_loss", metrics)
    return None


# --------------------------------------------------------------------------- moved camera

PATCH = 11
SEARCH = 12
GRID = (4, 4)
MAX_KEYPOINTS = 40
MIN_KEYPOINTS = 8
MATCH_NCC = 0.9
#: Median displacement in pixels (of the analysis frame) that counts as a moved view.
SHIFT_PIXELS = 4.0
#: Fraction of keypoints that must be found again, below this the view changed too much.
MIN_MATCH_FRACTION = 0.4
#: Matches must agree: the spread of displacements around the median, in pixels.
MAX_SPREAD = 3.0


@dataclass(frozen=True, slots=True)
class Keypoint:
    y: int
    x: int


def find_keypoints(gray: np.ndarray, *, max_points: int = MAX_KEYPOINTS) -> list[Keypoint]:
    """Harris-style corners, at most one per grid cell so they cover the whole frame.

    Points closer than ``PATCH + SEARCH`` to the border are skipped so the search window always
    fits inside the frame.
    """
    g = gray.astype(np.float32)
    h, w = g.shape
    margin = PATCH // 2 + SEARCH
    if h <= 2 * margin + 2 or w <= 2 * margin + 2:
        return []

    iy, ix = (np.asarray(a) for a in np.gradient(g))
    ixx, iyy, ixy = ix * ix, iy * iy, ix * iy

    def box(a: np.ndarray) -> np.ndarray:
        padded = np.pad(a, 1, mode="edge")
        total = np.zeros((h, w), dtype=np.float32)
        for dy in range(3):
            for dx in range(3):
                total += padded[dy : dy + h, dx : dx + w]
        return total

    sxx, syy, sxy = box(ixx), box(iyy), box(ixy)
    response = (sxx * syy - sxy * sxy) - 0.05 * (sxx + syy) ** 2

    points: list[tuple[float, int, int]] = []
    rows, cols = GRID
    ys = np.linspace(margin, h - margin, rows + 1).astype(int)
    xs = np.linspace(margin, w - margin, cols + 1).astype(int)
    for r in range(rows):
        for c in range(cols):
            cell = response[ys[r] : ys[r + 1], xs[c] : xs[c + 1]]
            if cell.size == 0:
                continue
            flat = int(np.argmax(cell))
            cy, cx = divmod(flat, cell.shape[1])
            value = float(cell[cy, cx])
            if value <= 0:
                continue
            points.append((value, int(ys[r]) + cy, int(xs[c]) + cx))
    points.sort(reverse=True)
    return [Keypoint(y, x) for _, y, x in points[:max_points]]


@dataclass(frozen=True, slots=True)
class ShiftEstimate:
    keypoints: int
    matched: int
    dx: float
    dy: float
    spread: float

    @property
    def magnitude(self) -> float:
        return float((self.dx**2 + self.dy**2) ** 0.5)

    @property
    def matched_fraction(self) -> float:
        return self.matched / self.keypoints if self.keypoints else 0.0


def _ncc_map(template: np.ndarray, window: np.ndarray) -> np.ndarray:
    """Normalised cross-correlation of ``template`` at every offset inside ``window``."""
    t = template - template.mean()
    t_norm = float(np.sqrt((t * t).sum()))
    patches = sliding_window_view(window, template.shape)
    mean = patches.mean(axis=(-1, -2), keepdims=True)
    centred = patches - mean
    num = (centred * t).sum(axis=(-1, -2))
    den = np.sqrt((centred * centred).sum(axis=(-1, -2))) * t_norm
    out = np.zeros_like(num)
    np.divide(num, den, out=out, where=den > 1e-6)
    return out  # type: ignore[no-any-return]


def estimate_shift(
    reference: np.ndarray, current: np.ndarray, keypoints: list[Keypoint]
) -> ShiftEstimate:
    """Median displacement of the reference keypoints found in ``current``."""
    ref = reference.astype(np.float32)
    cur = current.astype(np.float32)
    half = PATCH // 2
    shifts: list[tuple[int, int]] = []
    for kp in keypoints:
        template = ref[kp.y - half : kp.y + half + 1, kp.x - half : kp.x + half + 1]
        y0, x0 = kp.y - half - SEARCH, kp.x - half - SEARCH
        window = cur[y0 : kp.y + half + SEARCH + 1, x0 : kp.x + half + SEARCH + 1]
        if template.shape != (PATCH, PATCH) or window.shape != (
            PATCH + 2 * SEARCH,
            PATCH + 2 * SEARCH,
        ):
            continue
        scores = _ncc_map(template, window)
        best = int(np.argmax(scores))
        by, bx = divmod(best, scores.shape[1])
        if scores[by, bx] >= MATCH_NCC:
            shifts.append((by - SEARCH, bx - SEARCH))
    if not shifts:
        return ShiftEstimate(len(keypoints), 0, 0.0, 0.0, 0.0)
    arr = np.array(shifts, dtype=np.float32)
    med = np.median(arr, axis=0)
    spread = float(np.median(np.abs(arr - med).sum(axis=1)))
    return ShiftEstimate(len(keypoints), len(shifts), float(med[1]), float(med[0]), spread)


def detect_moved(estimate: ShiftEstimate) -> Finding | None:
    """Turn a shift estimate into a finding. Needs enough keypoints to mean anything."""
    if estimate.keypoints < MIN_KEYPOINTS:
        return None
    metrics = {
        "keypoints": float(estimate.keypoints),
        "matched": float(estimate.matched),
        "dx": round(estimate.dx, 2),
        "dy": round(estimate.dy, 2),
        "spread": round(estimate.spread, 2),
    }
    if estimate.matched_fraction < MIN_MATCH_FRACTION:
        return Finding("MOVED", "no_match", metrics)
    if estimate.magnitude >= SHIFT_PIXELS and estimate.spread <= MAX_SPREAD:
        return Finding("MOVED", "shift", metrics)
    return None


# --------------------------------------------------------------------------- monitor


class TamperMonitor:
    """Per camera state: reference frame, sharpness baseline and confirmation timers.

    ``observe`` takes a small grayscale frame and returns the findings that have held for at
    least ``confirm_seconds``. It samples at most once per ``interval`` seconds, so calling it
    for every decoded frame is cheap.
    """

    def __init__(
        self,
        *,
        interval: float = 2.0,
        confirm_seconds: float = 30.0,
        reference_refresh_seconds: float = 900.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.interval = interval
        self.confirm_seconds = confirm_seconds
        self.reference_refresh_seconds = reference_refresh_seconds
        self._clock = clock
        self._last_sample = -1e12
        self._reference: np.ndarray | None = None
        self._reference_at = 0.0
        self._keypoints: list[Keypoint] = []
        self._baseline: float | None = None
        self._first_seen: dict[str, float] = {}
        self._active: dict[str, Finding] = {}

    def reset(self) -> None:
        """Forget the reference, for example after a reconnect or a manual re-baseline."""
        self._reference = None
        self._keypoints = []
        self._baseline = None
        self._first_seen.clear()
        self._active.clear()

    def observe(self, gray: np.ndarray) -> list[Finding]:
        now = self._clock()
        if now - self._last_sample < self.interval:
            return list(self._active.values())
        self._last_sample = now

        found: dict[str, Finding] = {}
        blocked = detect_blocked_lens(gray, self._baseline)
        if blocked is not None:
            found[blocked.kind] = blocked
        elif self._reference is not None:
            moved = detect_moved(estimate_shift(self._reference, gray, self._keypoints))
            if moved is not None:
                found[moved.kind] = moved

        healthy = not found
        if healthy:
            sharp = sharpness(gray)
            self._baseline = (
                sharp if self._baseline is None else 0.95 * self._baseline + 0.05 * sharp
            )
            stale = now - self._reference_at >= self.reference_refresh_seconds
            if self._reference is None or stale:
                keypoints = find_keypoints(gray)
                if len(keypoints) >= MIN_KEYPOINTS:
                    self._reference = gray.copy()
                    self._keypoints = keypoints
                    self._reference_at = now

        for kind in list(self._first_seen):
            if kind not in found:
                del self._first_seen[kind]
                self._active.pop(kind, None)
        for kind, finding in found.items():
            started = self._first_seen.setdefault(kind, now)
            if now - started >= self.confirm_seconds:
                self._active[kind] = finding
        return list(self._active.values())
