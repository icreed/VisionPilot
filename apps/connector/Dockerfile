# On-site connector for a mini PC. Needs ffmpeg for the RTSP relay. It publishes no ports:
# every connection it makes is outbound, so run it without -p and with no inbound firewall rule.
FROM python:3.11-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY packages/core /app/packages/core
RUN pip install --no-cache-dir /app/packages/core

COPY apps/connector/pyproject.toml /app/apps/connector/
COPY apps/connector/visionpilot_connector /app/apps/connector/visionpilot_connector
RUN pip install --no-cache-dir /app/apps/connector

ENV PYTHONUNBUFFERED=1 \
    CONNECTOR_STATE_DIR=/var/lib/visionpilot-connector

# Holds the connector credential after `visionpilot-connector claim`.
VOLUME ["/var/lib/visionpilot-connector"]

CMD ["visionpilot-connector", "run"]
