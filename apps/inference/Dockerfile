# Inference worker.
#
# Railway has no GPUs — deploy this on Modal, RunPod, or Fly GPU. It runs on CPU for
# development and small fleets, but the cascade maths in ARCHITECTURE.md §2 assumes a GPU.
FROM python:3.11-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      libgl1 \
      libglib2.0-0 \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
# Base image ships an old setuptools with known CVEs; upgrade before installing packages
RUN pip install --no-cache-dir --upgrade pip "setuptools>=84.1.0"

# Contracts first: changes least often, so this layer stays cached.
COPY packages/contracts-py /app/packages/contracts-py
RUN pip install --no-cache-dir /app/packages/contracts-py

COPY apps/inference/pyproject.toml /app/apps/inference/
COPY apps/inference/visionpilot_inference /app/apps/inference/visionpilot_inference

# The 'models' extra pulls torch + ultralytics (~2GB). Installed here but deliberately
# optional in pyproject, so tests and CI can exercise the routing and cascade logic
# without it.
RUN pip install --no-cache-dir "/app/apps/inference[models]"

ENV PYTHONUNBUFFERED=1 \
    INFERENCE_DEVICE=cpu \
    # Ultralytics writes settings and downloaded weights here.
    YOLO_CONFIG_DIR=/tmp/ultralytics

# Pre-download the default checkpoints so the first frame does not wait on a download and
# so a network blip at startup cannot leave the worker unable to run.
RUN python -c "\
from ultralytics import YOLO; YOLO('yolo11n.pt'); YOLO('yolo11n-pose.pt')" || \
    echo 'weight prefetch skipped; will download on first use'

# Run unprivileged. /app stays writable for any weight download that happens at runtime.
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin vp \
 && mkdir -p /tmp/ultralytics \
 && chown -R vp /app /tmp/ultralytics
USER 10001

CMD ["visionpilot-inference"]
