# VisionPilot control plane.
#
# Serves HTTP, the Socket.IO live feed, the Redis Stream consumers, and the scheduled sweeps.
# Set RUN_BACKGROUND_WORKERS=false on replicas that should serve HTTP only.
FROM python:3.11-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      # asyncpg ships wheels, but a source build needs these if a wheel is ever unavailable.
      libpq5 \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Core first: it changes far less often than API code, so this layer stays cached across most
# rebuilds.
COPY packages/core /app/packages/core
RUN pip install --no-cache-dir /app/packages/core

COPY apps/api/pyproject.toml /app/apps/api/
COPY apps/api/app /app/apps/api/app
COPY apps/api/alembic /app/apps/api/alembic
COPY apps/api/alembic.ini /app/apps/api/
RUN pip install --no-cache-dir /app/apps/api

ENV PYTHONUNBUFFERED=1 \
    API_PORT=4000

WORKDIR /app/apps/api

EXPOSE 4000

# Migrations are deliberately NOT run here. A container that migrates on boot races with itself
# the moment you run two replicas; run `alembic upgrade head` as a release step instead.
CMD ["visionpilot-api"]
