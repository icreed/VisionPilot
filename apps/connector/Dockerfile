# On-site connector for a mini PC. Needs ffmpeg for the RTSP relay. It publishes no ports:
# every connection it makes is outbound, so run it without -p and with no inbound firewall rule.
FROM python:3.11-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
# Base image ships an old setuptools with known CVEs; upgrade before installing packages
RUN pip install --no-cache-dir --upgrade pip "setuptools>=84.1.0"

COPY packages/core /app/packages/core
RUN pip install --no-cache-dir /app/packages/core

COPY apps/connector/pyproject.toml /app/apps/connector/
COPY apps/connector/visionpilot_connector /app/apps/connector/visionpilot_connector
# BLE needs BlueZ and D-Bus from the host, so the image ships edge inference and local MQTT
# only. Install the ble extra on the host instead of in the container.
RUN pip install --no-cache-dir "/app/apps/connector[edge,mqtt]"

ENV PYTHONUNBUFFERED=1 \
    CONNECTOR_STATE_DIR=/var/lib/visionpilot-connector

# Run unprivileged. The state directory is created and owned by the service user, and a mounted
# volume must be writable by uid 10001.
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin vp \
 && mkdir -p /var/lib/visionpilot-connector \
 && chown vp /var/lib/visionpilot-connector
USER 10001

# Holds the connector credential after `visionpilot-connector claim`.
VOLUME ["/var/lib/visionpilot-connector"]

CMD ["visionpilot-connector", "run"]
