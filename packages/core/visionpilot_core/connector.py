"""Connector to cloud protocol: signed heartbeat and signed reply.

Reuses the device protocol primitives (canonical JSON, HMAC-SHA256, constant time compare) so
there is one signing scheme to audit. The connector holds one key, issued once when its
registration token is exchanged. Every message carries the connector id, a timestamp and a
signature over every other field.

Replay protection: the timestamp must be within ``MAX_SKEW_SECONDS`` of the verifier's clock,
and the API additionally requires it to be strictly newer than the last heartbeat it accepted,
so a captured heartbeat cannot be sent twice.

Nothing here raises on attacker-controlled input; verification returns a ``Rejection``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .devices.protocol import (
    MAX_REPORT_SKEW_SECONDS,
    Rejection,
    epoch,
    sign_message,
    signature_valid,
)

#: Seconds between heartbeats. A connector counts as online for three intervals.
HEARTBEAT_INTERVAL_SECONDS = 30
ONLINE_WINDOW_SECONDS = HEARTBEAT_INTERVAL_SECONDS * 3
MAX_SKEW_SECONDS = MAX_REPORT_SKEW_SECONDS

Capability = Literal["rtsp_relay", "ble_gateway", "mqtt_gateway"]


class ConnectorHeartbeat(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connector_id: str
    ts: int
    version: str = Field(max_length=40)
    uptime_s: int = Field(ge=0)
    #: State reports waiting for the cloud. Commands are never queued, so this counts state only.
    queue_depth: int = Field(default=0, ge=0, le=10_000_000)
    capabilities: list[Capability] = Field(default_factory=list, max_length=8)
    signature: str = ""


class AssignedSource(BaseModel):
    """A camera the connector must pull from the LAN. The URL may carry camera credentials."""

    model_config = ConfigDict(extra="forbid")

    source_id: str
    url: str
    sample_fps: float
    burst_fps: float


class HeartbeatReply(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connector_id: str
    #: Echo of the request timestamp, so a reply cannot be matched to another request.
    request_ts: int
    ts: int
    interval_s: int = HEARTBEAT_INTERVAL_SECONDS
    sources: list[AssignedSource] = Field(default_factory=list)
    signature: str = ""


def build_heartbeat(
    key: bytes,
    *,
    connector_id: str,
    version: str,
    uptime_s: int,
    queue_depth: int = 0,
    capabilities: list[Capability] | None = None,
    now: datetime | None = None,
) -> ConnectorHeartbeat:
    return sign_message(
        key,
        ConnectorHeartbeat(
            connector_id=connector_id,
            ts=epoch(now),
            version=version,
            uptime_s=uptime_s,
            queue_depth=queue_depth,
            capabilities=capabilities or [],
        ),
    )


def verify_heartbeat(
    key: bytes,
    heartbeat: ConnectorHeartbeat,
    *,
    expected_connector_id: str,
    now: datetime | None = None,
) -> Rejection | None:
    if not signature_valid(key, heartbeat):
        return Rejection.BAD_SIGNATURE
    if heartbeat.connector_id != expected_connector_id:
        return Rejection.WRONG_DEVICE
    drift = heartbeat.ts - epoch(now)
    if drift > MAX_SKEW_SECONDS:
        return Rejection.NOT_YET_VALID
    if -drift > MAX_SKEW_SECONDS:
        return Rejection.EXPIRED
    return None


def build_reply(
    key: bytes,
    *,
    connector_id: str,
    request_ts: int,
    sources: list[AssignedSource],
    now: datetime | None = None,
) -> HeartbeatReply:
    return sign_message(
        key,
        HeartbeatReply(
            connector_id=connector_id, request_ts=request_ts, ts=epoch(now), sources=sources
        ),
    )


def verify_reply(
    key: bytes,
    reply: HeartbeatReply,
    *,
    expected_connector_id: str,
    request_ts: int,
) -> Rejection | None:
    if not signature_valid(key, reply):
        return Rejection.BAD_SIGNATURE
    if reply.connector_id != expected_connector_id or reply.request_ts != request_ts:
        return Rejection.WRONG_DEVICE
    return None


__all__ = [
    "AssignedSource",
    "ConnectorHeartbeat",
    "HEARTBEAT_INTERVAL_SECONDS",
    "HeartbeatReply",
    "ONLINE_WINDOW_SECONDS",
    "build_heartbeat",
    "build_reply",
    "verify_heartbeat",
    "verify_reply",
]
