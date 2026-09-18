"""Stage 0: motion gating.

The cheapest and most valuable stage in the cascade. It typically discards 90-97% of
frames for a few hundred microseconds each, which is what makes the GPU budget at 1,000
cameras plausible at all — see ARCHITECTURE.md §2.
"""

from __future__ import annotations

import cv2
import numpy as np


class MotionGate:
    """Frame-differencing gate with a warm-up and slow background adaptation.

    Plain consecutive-frame differencing is deliberately *not* used alone: it misses a
    subject who enters and then stands still, which is precisely the loitering case.
    A slowly-adapting background reference keeps a stationary newcomer "in motion" for
    long enough to matter, while gradual light changes fade into the background.
    """

    def __init__(
        self,
        threshold: float,
        pixel_delta: int,
        analysis_width: int,
        warmup_frames: int = 5,
        background_alpha: float = 0.02,
    ) -> None:
        self.threshold = threshold
        self.pixel_delta = pixel_delta
        self.analysis_width = analysis_width
        self.warmup_frames = warmup_frames
        self.background_alpha = background_alpha

        self._background: np.ndarray | None = None
        self._frames_seen = 0

    def _prepare(self, frame: np.ndarray) -> np.ndarray:
        height, width = frame.shape[:2]
        if width > self.analysis_width:
            scale = self.analysis_width / width
            frame = cv2.resize(
                frame,
                (self.analysis_width, max(1, int(height * scale))),
                interpolation=cv2.INTER_AREA,
            )
        grey = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        # Blur before differencing: sensor noise on a dark night-time image otherwise
        # reads as motion across the whole frame.
        return cv2.GaussianBlur(grey, (5, 5), 0)

    def score(self, frame: np.ndarray) -> float:
        """Return the fraction of the frame that changed, 0..1."""
        prepared = self._prepare(frame).astype(np.float32)
        self._frames_seen += 1

        if self._background is None:
            self._background = prepared
            return 0.0

        delta = cv2.absdiff(prepared, self._background)
        changed = int(np.count_nonzero(delta > self.pixel_delta))
        ratio = changed / float(delta.size)

        # Adapt slowly toward the current frame.
        self._background = (
            1.0 - self.background_alpha
        ) * self._background + self.background_alpha * prepared

        # Suppress the first few frames: the background reference is still settling and
        # would otherwise fire a burst of candidates on every reconnect.
        if self._frames_seen <= self.warmup_frames:
            return 0.0

        return ratio

    def passes(self, frame: np.ndarray) -> tuple[bool, float]:
        score = self.score(frame)
        return score >= self.threshold, score

    def reset(self) -> None:
        """Called on reconnect — the old background belongs to a stale view."""
        self._background = None
        self._frames_seen = 0
