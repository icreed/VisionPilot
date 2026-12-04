# Ingest worker. Needs ffmpeg, which is why this is a container rather than a
# plain Python process.
FROM python:3.11-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ffmpeg \
      # opencv-python-headless still needs these at runtime
      libgl1 \
      libglib2.0-0 \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
# Base image ships an old setuptools with known CVEs; upgrade before installing packages
RUN pip install --no-cache-dir --upgrade pip "setuptools>=84.1.0"

# Contracts package first: it changes far less often than worker code, so this layer
# stays cached across most rebuilds.
COPY packages/contracts-py /app/packages/contracts-py
RUN pip install --no-cache-dir /app/packages/contracts-py

COPY apps/ingest/pyproject.toml /app/apps/ingest/
COPY apps/ingest/visionpilot_ingest /app/apps/ingest/visionpilot_ingest
RUN pip install --no-cache-dir /app/apps/ingest

ENV PYTHONUNBUFFERED=1 \
    RING_BUFFER_DIR=/var/lib/visionpilot/ringbuffer

# Ring buffer writes continuously. Mount a volume here in production — a container
# filesystem will work but adds write amplification on the overlay driver.
VOLUME ["/var/lib/visionpilot/ringbuffer"]

# Run unprivileged. The ring buffer volume must be writable by uid 10001.
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin vp \
 && mkdir -p /var/lib/visionpilot/ringbuffer \
 && chown -R vp /var/lib/visionpilot
USER 10001

CMD ["visionpilot-ingest"]
