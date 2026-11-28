"""Edge inference stages 0 and 1 on the connector (P3-05).

Stage 0 is frame-differencing motion gating, the same idea as ``apps/ingest`` ``MotionGate``
(kept separate so the connector does not depend on the ingest package). Stage 1 is an optional
person check with OpenCV's built-in HOG people detector, which needs no model download. It is
a coarse filter that cuts upload volume, not an accurate detector: cloud inference still
decides what is an event. Pass any ``PersonDetector`` to replace it.

Both need ``numpy`` and ``opencv-python-headless`` (the ``edge`` extra). ``EdgeUnavailable`` is
raised when they are missing so the caller can refuse to start rather than run unfiltered.

Measured effect is exposed as ``EdgeStats.reduction`` (fraction of frames not uploaded). The
number depends on the scene; it has not been measured on a real camera.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


class EdgeUnavailable(RuntimeError):
    pass


def _imports() -> tuple[Any, Any]:
    try:
        import cv2
        import numpy as np
    except ImportError as exc:
        raise EdgeUnavailable("install the 'edge' extra (numpy, opencv-python-headless)") from exc
    return cv2, np


def decode_jpeg(jpeg: bytes) -> Any:
    cv2, np = _imports()
    image = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError("not a decodable JPEG")
    return image


class PersonDetector(Protocol):
    def has_person(self, image: Any) -> bool: ...


class HogPersonDetector:
    """OpenCV HOG + linear SVM people detector. Cheap, coarse, CPU only."""

    def __init__(self, analysis_width: int = 480) -> None:
        cv2, _ = _imports()
        if not hasattr(cv2, "HOGDescriptor"):
            # OpenCV 5 builds do not ship the HOG people detector. Pin opencv 4.x or pass
            # another ``PersonDetector``.
            raise EdgeUnavailable("this OpenCV build has no HOGDescriptor")
        self._cv2 = cv2
        self._hog = cv2.HOGDescriptor()
        self._hog.setSVMDetector(cv2.HOGDescriptor_getDefaultPeopleDetector())
        self._width = analysis_width

    def has_person(self, image: Any) -> bool:
        height, width = image.shape[:2]
        if width > self._width:
            scale = self._width / width
            image = self._cv2.resize(image, (self._width, max(1, int(height * scale))))
        rects, _weights = self._hog.detectMultiScale(image, winStride=(8, 8), padding=(8, 8))
        return len(rects) > 0


class MotionGate:
    """Fraction of pixels that changed against a slowly adapting background."""

    def __init__(
        self,
        threshold: float = 0.01,
        pixel_delta: int = 25,
        analysis_width: int = 320,
        warmup_frames: int = 3,
        background_alpha: float = 0.02,
    ) -> None:
        self._cv2, self._np = _imports()
        self.threshold = threshold
        self.pixel_delta = pixel_delta
        self.analysis_width = analysis_width
        self.warmup_frames = warmup_frames
        self.background_alpha = background_alpha
        self._background: Any = None
        self._seen = 0

    def score(self, image: Any) -> float:
        cv2, np = self._cv2, self._np
        height, width = image.shape[:2]
        if width > self.analysis_width:
            scale = self.analysis_width / width
            image = cv2.resize(
                image,
                (self.analysis_width, max(1, int(height * scale))),
                interpolation=cv2.INTER_AREA,
            )
        grey = cv2.GaussianBlur(cv2.cvtColor(image, cv2.COLOR_BGR2GRAY), (5, 5), 0)
        current = grey.astype(np.float32)
        self._seen += 1
        if self._background is None or self._background.shape != current.shape:
            self._background = current
            return 0.0
        delta = cv2.absdiff(current, self._background)
        ratio = float(np.count_nonzero(delta > self.pixel_delta)) / float(delta.size)
        self._background = (
            1.0 - self.background_alpha
        ) * self._background + self.background_alpha * current
        return 0.0 if self._seen <= self.warmup_frames else ratio


@dataclass(slots=True)
class EdgeStats:
    seen: int = 0
    motion_passed: int = 0
    person_passed: int = 0

    @property
    def reduction(self) -> float:
        """Fraction of frames kept local (not uploaded). 0 when nothing was seen."""
        if self.seen == 0:
            return 0.0
        kept = self.person_passed
        return 1.0 - kept / self.seen


@dataclass(frozen=True, slots=True)
class Decision:
    keep: bool
    motion: float


class EdgeSelector:
    """Per camera: Stage 0 motion, then Stage 1 person (when a detector is given)."""

    def __init__(
        self,
        gate: MotionGate,
        detector: PersonDetector | None = None,
        stats: EdgeStats | None = None,
    ) -> None:
        self._gate = gate
        self._detector = detector
        self.stats = stats or EdgeStats()

    def decide(self, jpeg: bytes) -> Decision:
        """A frame that cannot be decoded is not kept: nothing unreadable is uploaded."""
        self.stats.seen += 1
        try:
            image = decode_jpeg(jpeg)
        except ValueError:
            return Decision(False, 0.0)
        score = self._gate.score(image)
        if score < self._gate.threshold:
            return Decision(False, score)
        self.stats.motion_passed += 1
        if self._detector is not None and not self._detector.has_person(image):
            return Decision(False, score)
        self.stats.person_passed += 1
        return Decision(True, min(1.0, score))
