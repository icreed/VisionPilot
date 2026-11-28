"""Privacy masks applied on the connector before a frame is selected or stored (P5-24, site side).

``MASKS_FILE`` is JSON ``{"<source_id>": [[[x, y], ...], ...]}``: polygons in normalised 0..1
coordinates, so a resolution change does not shift them. Masked regions are filled black. The
file stays on the site and is never sent to the cloud.

The relay treats any exception from the mask as "drop the frame" (fail closed). A camera with no
entry in the file is passed through unchanged; that is an explicit configuration choice, so list
every camera that needs a mask.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .edge import _imports, decode_jpeg


class MaskConfigError(ValueError):
    pass


def load_masks(path: Path) -> dict[str, list[list[tuple[float, float]]]]:
    raw = json.loads(path.read_text())
    if not isinstance(raw, dict):
        raise MaskConfigError("masks file must be an object keyed by source id")
    masks: dict[str, list[list[tuple[float, float]]]] = {}
    for source_id, polygons in raw.items():
        parsed: list[list[tuple[float, float]]] = []
        for polygon in polygons:
            points = [(float(x), float(y)) for x, y in polygon]
            if len(points) < 3 or any(not (0.0 <= v <= 1.0) for p in points for v in p):
                raise MaskConfigError(f"bad polygon for {source_id}")
            parsed.append(points)
        masks[str(source_id)] = parsed
    return masks


class PolygonMask:
    """``MaskHook``: black out the configured polygons of a JPEG."""

    def __init__(
        self, masks: dict[str, list[list[tuple[float, float]]]], quality: int = 90
    ) -> None:
        self._cv2, self._np = _imports()  # fail at startup if OpenCV is missing
        self._masks = masks
        self._quality = quality

    def __call__(self, jpeg: bytes, source_id: str) -> bytes:
        polygons = self._masks.get(source_id)
        if not polygons:
            return jpeg
        cv2, np = self._cv2, self._np
        image: Any = decode_jpeg(jpeg)
        height, width = image.shape[:2]
        for polygon in polygons:
            points = np.array(
                [[round(x * (width - 1)), round(y * (height - 1))] for x, y in polygon],
                dtype=np.int32,
            )
            cv2.fillPoly(image, [points], (0, 0, 0))
        ok, encoded = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, self._quality])
        if not ok:
            raise ValueError("could not re-encode masked frame")
        return bytes(encoded.tobytes())
