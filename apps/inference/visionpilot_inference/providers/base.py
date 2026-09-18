"""Provider interfaces, one per capability.

A provider knows how to run *a kind of model*. It does not know which model — that comes
from the ModelBinding the router resolved — and it certainly does not know which preset
asked. That separation is what lets an admin swap a checkpoint, or move a preset from a
hosted VLM to a fine-tuned one, without touching worker code.
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

import numpy as np
from visionpilot_contracts import Detection, Pose, VlmVerdict


@runtime_checkable
class ObjectDetector(Protocol):
    """Stage 1: the cheap gate that decides whether anything is worth looking at."""

    async def detect(
        self,
        frames: list[np.ndarray],
        classes: list[str],
        min_confidence: float,
        params: dict[str, Any],
    ) -> list[list[Detection]]:
        """Detect in a batch. Returns one list of detections per input frame.

        Batched because a single frame wastes most of a GPU call. Implementations must
        preserve input order — callers zip results back onto candidates positionally.
        """
        ...


@runtime_checkable
class PoseEstimator(Protocol):
    """Stage 2: a specialist, run only on frames Stage 1 has already promoted."""

    async def estimate(
        self,
        frames: list[np.ndarray],
        min_confidence: float,
        params: dict[str, Any],
    ) -> list[list[Pose]]:
        ...


@runtime_checkable
class VlmJudge(Protocol):
    """Stage 3: the expensive, differentiated stage that applies the user's context."""

    async def judge(
        self,
        frame_jpeg: bytes,
        prompt: str,
        params: dict[str, Any],
    ) -> VlmVerdict:
        ...


class ProviderError(RuntimeError):
    """A provider failed in a way the cascade should record but survive.

    Stage failures are non-fatal by design: a partial result (Stage 1 detections without
    a Stage 3 verdict) is still worth sending, because the preset can often decide from
    geometry alone. Dropping the whole frame would turn a provider hiccup into a missed
    intrusion.
    """
