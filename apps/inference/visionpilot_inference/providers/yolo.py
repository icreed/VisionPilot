"""Ultralytics YOLO providers for Stage 1 detection and Stage 2 pose.

``ultralytics`` and ``torch`` are imported lazily inside ``_load`` rather than at module
scope. That keeps the routing, cascade, and VLM logic importable and testable without a
2GB dependency tree, and it means a worker configured with only hosted VLM bindings does
not need torch installed at all.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import numpy as np
from visionpilot_contracts import Box, Detection, Keypoint, Pose

from ..config import settings
from .base import ProviderError

log = logging.getLogger(__name__)

# COCO keypoint order, which is what every YOLO pose checkpoint emits. The preset's
# torso-angle and flatness helpers look these up by name, so the order matters.
COCO_KEYPOINTS = (
    "nose",
    "left_eye",
    "right_eye",
    "left_ear",
    "right_ear",
    "left_shoulder",
    "right_shoulder",
    "left_elbow",
    "right_elbow",
    "left_wrist",
    "right_wrist",
    "left_hip",
    "right_hip",
    "left_knee",
    "right_knee",
    "left_ankle",
    "right_ankle",
)


class _UltralyticsBase:
    """Shared model cache.

    Models are cached per ``model_ref`` and loaded once. Loading a checkpoint takes
    seconds and allocates GPU memory, so doing it per frame would be catastrophic — but
    it also means a worker holding several bindings holds several models resident, which
    is the real constraint on how many bindings one GPU can serve.
    """

    _cache: dict[str, Any] = {}
    _lock = asyncio.Lock()

    async def _load(self, model_ref: str) -> Any:
        async with self._lock:
            if model_ref in self._cache:
                return self._cache[model_ref]

            try:
                from ultralytics import YOLO  # noqa: PLC0415 - deliberate lazy import
            except ImportError as exc:
                raise ProviderError(
                    "ultralytics is not installed. Install the 'models' extra: "
                    "pip install '.[models]'"
                ) from exc

            log.info("loading model %s onto %s", model_ref, settings.INFERENCE_DEVICE)
            loop = asyncio.get_running_loop()
            # Loading is blocking and CPU/GPU-bound; keep it off the event loop.
            model = await loop.run_in_executor(None, YOLO, model_ref)
            try:
                model.to(settings.INFERENCE_DEVICE)
            except Exception as exc:  # noqa: BLE001
                raise ProviderError(
                    f"could not move {model_ref} to {settings.INFERENCE_DEVICE}: {exc}"
                ) from exc

            self._cache[model_ref] = model
            return model


class YoloObjectDetector(_UltralyticsBase):
    def __init__(self, model_ref: str) -> None:
        self.model_ref = model_ref

    async def detect(
        self,
        frames: list[np.ndarray],
        classes: list[str],
        min_confidence: float,
        params: dict[str, Any],
    ) -> list[list[Detection]]:
        if not frames:
            return []

        model = await self._load(self.model_ref)

        # Translate class names to the checkpoint's own indices and let the model filter.
        # Filtering inside the model is meaningfully cheaper than post-filtering, since
        # NMS then runs over fewer candidates.
        name_to_index = {str(v).lower(): int(k) for k, v in model.names.items()}
        wanted = [name_to_index[c.lower()] for c in classes if c.lower() in name_to_index]
        unknown = [c for c in classes if c.lower() not in name_to_index]
        if unknown:
            log.warning(
                "model %s does not know class(es) %s; ignoring them",
                self.model_ref,
                unknown,
            )
        if classes and not wanted:
            # Every requested class is unknown to this checkpoint. Returning empty is
            # correct: nothing can match.
            return [[] for _ in frames]

        loop = asyncio.get_running_loop()

        def _run() -> Any:
            return model.predict(
                frames,
                conf=min_confidence,
                iou=float(params.get("iou", 0.45)),
                imgsz=int(params.get("imgsz", 640)),
                classes=wanted or None,
                device=settings.INFERENCE_DEVICE,
                verbose=False,
                half=bool(params.get("halfPrecision", False))
                and settings.INFERENCE_DEVICE != "cpu",
            )

        try:
            results = await loop.run_in_executor(None, _run)
        except Exception as exc:  # noqa: BLE001
            raise ProviderError(f"detection failed: {exc}") from exc

        output: list[list[Detection]] = []
        for result in results:
            detections: list[Detection] = []
            boxes = getattr(result, "boxes", None)
            if boxes is None:
                output.append(detections)
                continue

            height, width = result.orig_shape[:2]
            for box in boxes:
                x1, y1, x2, y2 = (float(v) for v in box.xyxy[0].tolist())
                class_index = int(box.cls[0].item())
                track_id = None
                if getattr(box, "id", None) is not None:
                    track_id = str(int(box.id[0].item()))

                detections.append(
                    Detection(
                        label=str(model.names.get(class_index, class_index)),
                        confidence=float(box.conf[0].item()),
                        # Normalised so downstream zone maths is resolution-independent.
                        box=Box(
                            x1=x1 / width,
                            y1=y1 / height,
                            x2=x2 / width,
                            y2=y2 / height,
                        ),
                        trackId=track_id,
                    )
                )
            output.append(detections)

        return output


class YoloPoseEstimator(_UltralyticsBase):
    def __init__(self, model_ref: str) -> None:
        self.model_ref = model_ref

    async def estimate(
        self,
        frames: list[np.ndarray],
        min_confidence: float,
        params: dict[str, Any],
    ) -> list[list[Pose]]:
        if not frames:
            return []

        model = await self._load(self.model_ref)
        loop = asyncio.get_running_loop()

        def _run() -> Any:
            return model.predict(
                frames,
                conf=min_confidence,
                imgsz=int(params.get("imgsz", 640)),
                device=settings.INFERENCE_DEVICE,
                verbose=False,
            )

        try:
            results = await loop.run_in_executor(None, _run)
        except Exception as exc:  # noqa: BLE001
            raise ProviderError(f"pose estimation failed: {exc}") from exc

        output: list[list[Pose]] = []
        for result in results:
            poses: list[Pose] = []
            boxes = getattr(result, "boxes", None)
            keypoints = getattr(result, "keypoints", None)
            if boxes is None or keypoints is None:
                output.append(poses)
                continue

            height, width = result.orig_shape[:2]
            xy = keypoints.xy.cpu().numpy() if hasattr(keypoints.xy, "cpu") else keypoints.xy
            confs = None
            if getattr(keypoints, "conf", None) is not None:
                confs = (
                    keypoints.conf.cpu().numpy()
                    if hasattr(keypoints.conf, "cpu")
                    else keypoints.conf
                )

            for index, box in enumerate(boxes):
                x1, y1, x2, y2 = (float(v) for v in box.xyxy[0].tolist())

                points: list[Keypoint] = []
                if index < len(xy):
                    for k_index, (kx, ky) in enumerate(xy[index]):
                        if k_index >= len(COCO_KEYPOINTS):
                            break
                        confidence = 0.0
                        if confs is not None and index < len(confs):
                            confidence = float(confs[index][k_index])
                        points.append(
                            Keypoint(
                                name=COCO_KEYPOINTS[k_index],
                                x=float(kx) / width,
                                y=float(ky) / height,
                                confidence=confidence,
                            )
                        )

                poses.append(
                    Pose(
                        box=Box(
                            x1=x1 / width,
                            y1=y1 / height,
                            x2=x2 / width,
                            y2=y2 / height,
                        ),
                        confidence=float(box.conf[0].item()),
                        keypoints=points,
                        trackId=None,
                    )
                )
            output.append(poses)

        return output
