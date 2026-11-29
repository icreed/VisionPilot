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

import hashlib
import hmac
import os
from datetime import datetime
from typing import Literal, TypeVar

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import BaseModel, ConfigDict, Field

from .devices.protocol import (
    MAX_REPORT_SKEW_SECONDS,
    Rejection,
    canonical_json,
    epoch,
    sign_bytes,
    sign_message,
    signature_valid,
)

#: Seconds between heartbeats. A connector counts as online for three intervals.
HEARTBEAT_INTERVAL_SECONDS = 30
ONLINE_WINDOW_SECONDS = HEARTBEAT_INTERVAL_SECONDS * 3
MAX_SKEW_SECONDS = MAX_REPORT_SKEW_SECONDS

MAX_STATE_BATCH = 100
MAX_POLL_COMMANDS = 20
#: Upper bound on one uploaded frame. The API enforces it before reading the whole body.
MAX_FRAME_BYTES = 2_000_000
#: Upper bound on one uploaded clip (MP4). Checked from the declared length before reading.
MAX_CLIP_BYTES = 20_000_000
#: Device keys per page of the key distribution reply.
MAX_KEYS_PAGE = 50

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


# ---------------------------------------------------------------- command channel
#
# The cloud never connects to the site. The connector polls with a signed request and receives
# the commands waiting for it, each already signed for its device. The connector verifies them
# again with the device key (``CommandForwarder``) before forwarding, so a compromised channel
# cannot actuate a device.


class RelayedCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")

    command_id: str = Field(max_length=64)
    device_id: str = Field(max_length=64)
    #: The device command envelope as canonical JSON, exactly as the device will verify it.
    payload: str = Field(max_length=4000)


class CommandPoll(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connector_id: str
    ts: int
    signature: str = ""


class CommandPollReply(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connector_id: str
    request_ts: int
    ts: int
    commands: list[RelayedCommand] = Field(default_factory=list, max_length=MAX_POLL_COMMANDS)
    signature: str = ""


class StateUpload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: Device topic the message arrived on. The API re-parses it and checks device ownership.
    topic: str = Field(max_length=200)
    #: Device message (signed by the device) as UTF-8 text.
    payload: str = Field(max_length=4000)
    received_at: int


class StateBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connector_id: str
    ts: int
    items: list[StateUpload] = Field(max_length=MAX_STATE_BATCH)
    signature: str = ""


class StateReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connector_id: str
    request_ts: int
    ts: int
    accepted: int = Field(ge=0)
    signature: str = ""


# ---------------------------------------------------------------- device key distribution
#
# The connector must hold the signing key of each device it may command. Keys are never sent
# in the clear and never stored by the connector on disk: the reply carries each key sealed with
# AES-GCM under a wrap key derived from that connector's own signing key, and bound (as AAD) to
# the connector id, device id and key version. Another connector, or a key moved to another
# device or version, fails to open. The whole reply is also signed.


class CommandKeyEntry(BaseModel):
    """A platform Ed25519 public key the device accepts commands under. Public, sent as is."""

    model_config = ConfigDict(extra="forbid")

    kid: str = Field(min_length=1, max_length=32)
    public_key: str = Field(pattern=r"^[0-9a-f]{64}$")


class DeviceKeyEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device_id: str
    #: Increases on every rotation.
    version: int = Field(ge=1)
    #: Current key, sealed (``hex(nonce):hex(ciphertext)``).
    wrapped: str = Field(max_length=300)
    #: Previous key, sealed, present only during the rotation overlap.
    previous_wrapped: str | None = Field(default=None, max_length=300)
    previous_expires_at: int | None = None
    #: Key ids of the HMAC keys above. ``None`` is the legacy key without an id.
    key_id: str | None = Field(default=None, max_length=32)
    previous_key_id: str | None = Field(default=None, max_length=32)
    #: A key pushed to the device that has not been confirmed yet, sealed like the others. The
    #: platform may sign with it right after confirmation, before the next key sync.
    pending_wrapped: str | None = Field(default=None, max_length=300)
    pending_key_id: str | None = Field(default=None, max_length=32)
    #: Ed25519 public keys for commands, and whether the device requires them.
    command_keys: list[CommandKeyEntry] = Field(default_factory=list, max_length=2)
    require_ed25519: bool = False


class DeviceKeysRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connector_id: str
    ts: int
    #: Keyset cursor: the last device id of the previous page, empty for the first page.
    after: str = Field(default="", max_length=64)
    signature: str = ""


class DeviceKeysReply(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connector_id: str
    request_ts: int
    ts: int
    keys: list[DeviceKeyEntry] = Field(default_factory=list, max_length=MAX_KEYS_PAGE)
    #: Pass as ``after`` to get the next page, ``None`` on the last page.
    next_cursor: str | None = None
    signature: str = ""


def _wrap_key(connector_key: bytes) -> bytes:
    return hmac.new(connector_key, b"visionpilot/device-key-wrap/v1", hashlib.sha256).digest()


def _wrap_aad(connector_id: str, device_id: str, version: int, slot: str) -> bytes:
    return f"{connector_id}|{device_id}|{version}|{slot}".encode()


def wrap_device_key(
    connector_key: bytes,
    device_key: bytes,
    *,
    connector_id: str,
    device_id: str,
    version: int,
    slot: str = "current",
) -> str:
    nonce = os.urandom(12)
    sealed = AESGCM(_wrap_key(connector_key)).encrypt(
        nonce, device_key, _wrap_aad(connector_id, device_id, version, slot)
    )
    return f"{nonce.hex()}:{sealed.hex()}"


def unwrap_device_key(
    connector_key: bytes,
    wrapped: str,
    *,
    connector_id: str,
    device_id: str,
    version: int,
    slot: str = "current",
) -> bytes | None:
    """Open a sealed device key. ``None`` for anything that does not authenticate."""
    try:
        nonce_hex, sealed_hex = wrapped.split(":", 1)
        return AESGCM(_wrap_key(connector_key)).decrypt(
            bytes.fromhex(nonce_hex),
            bytes.fromhex(sealed_hex),
            _wrap_aad(connector_id, device_id, version, slot),
        )
    except (ValueError, InvalidTag):
        return None


# ---------------------------------------------------------------- ONVIF discovery relay
#
# The cloud cannot see the site's multicast domain, so a cloud-requested WS-Discovery scan runs
# on the connector. The connector asks (signed poll), the cloud answers with the scan requests
# it is owed (signed reply, so a network attacker cannot make the site scan), and the connector
# uploads what it found (signed request). Replies are parsed on the site with the shared parser
# and sanitised again by the cloud, which never trusts the list.

MAX_DISCOVERY_REQUESTS = 4
MAX_DISCOVERY_LISTEN_SECONDS = 10
MAX_DISCOVERY_RESULTS = 256


class DiscoveryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(max_length=64)
    listen_seconds: int = Field(default=3, ge=1, le=MAX_DISCOVERY_LISTEN_SECONDS)


class DiscoveryPoll(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connector_id: str
    ts: int
    signature: str = ""


class DiscoveryPollReply(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connector_id: str
    request_ts: int
    ts: int
    requests: list[DiscoveryRequest] = Field(
        default_factory=list, max_length=MAX_DISCOVERY_REQUESTS
    )
    signature: str = ""


class DiscoveredItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    address: str = Field(max_length=64)
    xaddrs: list[str] = Field(default_factory=list, max_length=8)
    urn: str | None = Field(default=None, max_length=200)
    name: str | None = Field(default=None, max_length=200)
    hardware: str | None = Field(default=None, max_length=200)
    location: str | None = Field(default=None, max_length=200)


class DiscoveryResults(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connector_id: str
    ts: int
    request_id: str = Field(max_length=64)
    items: list[DiscoveredItem] = Field(default_factory=list, max_length=MAX_DISCOVERY_RESULTS)
    signature: str = ""


class DiscoveryReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connector_id: str
    request_ts: int
    ts: int
    accepted: int = Field(ge=0)
    signature: str = ""


S = TypeVar(
    "S",
    ConnectorHeartbeat,
    CommandPoll,
    StateBatch,
    DeviceKeysRequest,
    DiscoveryPoll,
    DiscoveryResults,
)
R = TypeVar(
    "R",
    HeartbeatReply,
    CommandPollReply,
    StateReceipt,
    DeviceKeysReply,
    DiscoveryPollReply,
    DiscoveryReceipt,
)


M = TypeVar(
    "M",
    ConnectorHeartbeat,
    CommandPoll,
    StateBatch,
    DeviceKeysRequest,
    HeartbeatReply,
    CommandPollReply,
    StateReceipt,
    DeviceKeysReply,
    DiscoveryPoll,
    DiscoveryResults,
    DiscoveryPollReply,
    DiscoveryReceipt,
)


def sign_request(key: bytes, request: M) -> M:
    """Sign a connector request, or a cloud reply (tests and the cloud sign replies too)."""
    return sign_message(key, request)


def verify_request(
    key: bytes, request: S, *, expected_connector_id: str, now: datetime | None = None
) -> Rejection | None:
    """Signature, connector id and clock skew for any connector request."""
    if not signature_valid(key, request):
        return Rejection.BAD_SIGNATURE
    if request.connector_id != expected_connector_id:
        return Rejection.WRONG_DEVICE
    drift = request.ts - epoch(now)
    if drift > MAX_SKEW_SECONDS:
        return Rejection.NOT_YET_VALID
    if -drift > MAX_SKEW_SECONDS:
        return Rejection.EXPIRED
    return None


def verify_response(
    key: bytes, reply: R, *, expected_connector_id: str, request_ts: int
) -> Rejection | None:
    if not signature_valid(key, reply):
        return Rejection.BAD_SIGNATURE
    if reply.connector_id != expected_connector_id or reply.request_ts != request_ts:
        return Rejection.WRONG_DEVICE
    return None


# ---------------------------------------------------------------- frame upload
#
# Frames are binary, so the request is signed through headers instead of a JSON body. The
# signature covers the connector, the camera, the timestamp and the SHA-256 of the body, so a
# captured signature cannot be attached to another frame or camera.

FRAME_HEADER_CONNECTOR = "x-connector-id"
FRAME_HEADER_SOURCE = "x-source-id"
FRAME_HEADER_TS = "x-timestamp"
FRAME_HEADER_SIGNATURE = "x-signature"
FRAME_HEADER_MOTION = "x-motion-score"
#: Hex SHA-256 of the body. Signed, so the server can check the signature before it reads the
#: body and then compare the digest of what it actually received.
FRAME_HEADER_SHA256 = "x-content-sha256"


def frame_signature(
    key: bytes, *, connector_id: str, source_id: str, ts: int, body: bytes, motion: float = 0.0
) -> str:
    return frame_signature_for_digest(
        key,
        connector_id=connector_id,
        source_id=source_id,
        ts=ts,
        sha256=hashlib.sha256(body).hexdigest(),
        motion=motion,
    )


def frame_signature_for_digest(
    key: bytes, *, connector_id: str, source_id: str, ts: int, sha256: str, motion: float = 0.0
) -> str:
    return sign_bytes(
        key,
        canonical_json(
            {
                "connector_id": connector_id,
                "source_id": source_id,
                "ts": ts,
                "motion": round(motion, 4),
                "sha256": sha256,
            }
        ),
    )


def verify_frame_header(
    key: bytes,
    *,
    connector_id: str,
    source_id: str,
    ts: int,
    signature: str,
    sha256: str,
    motion: float = 0.0,
    now: datetime | None = None,
) -> Rejection | None:
    """Check the signature over the claimed body digest, before the body is read.

    The caller must then confirm that the SHA-256 of the received body equals ``sha256``.
    """
    expected = frame_signature_for_digest(
        key, connector_id=connector_id, source_id=source_id, ts=ts, sha256=sha256, motion=motion
    )
    if not hmac.compare_digest(expected, signature):
        return Rejection.BAD_SIGNATURE
    drift = ts - epoch(now)
    if drift > MAX_SKEW_SECONDS:
        return Rejection.NOT_YET_VALID
    if -drift > MAX_SKEW_SECONDS:
        return Rejection.EXPIRED
    return None


# ---------------------------------------------------------------- clip upload
#
# Same scheme as frames, with a ``kind`` field in the signed payload so a frame signature can
# never be accepted as a clip signature or the other way round.

CLIP_HEADER_DURATION = "x-clip-duration-ms"
#: Optional. When present the event id is part of the signed material, so a captured upload
#: cannot be re-linked to a different event.
CLIP_HEADER_EVENT = "x-event-id"


def clip_signature_for_digest(
    key: bytes,
    *,
    connector_id: str,
    source_id: str,
    ts: int,
    sha256: str,
    event_id: str | None = None,
) -> str:
    material: dict[str, object] = {
        "kind": "clip",
        "connector_id": connector_id,
        "source_id": source_id,
        "ts": ts,
        "sha256": sha256,
    }
    if event_id:
        material["event_id"] = event_id
    return sign_bytes(key, canonical_json(material))


def verify_clip_header(
    key: bytes,
    *,
    connector_id: str,
    source_id: str,
    ts: int,
    signature: str,
    sha256: str,
    event_id: str | None = None,
    now: datetime | None = None,
) -> Rejection | None:
    expected = clip_signature_for_digest(
        key,
        connector_id=connector_id,
        source_id=source_id,
        ts=ts,
        sha256=sha256,
        event_id=event_id,
    )
    if not hmac.compare_digest(expected, signature):
        return Rejection.BAD_SIGNATURE
    drift = ts - epoch(now)
    if drift > MAX_SKEW_SECONDS:
        return Rejection.NOT_YET_VALID
    if -drift > MAX_SKEW_SECONDS:
        return Rejection.EXPIRED
    return None


def verify_frame(
    key: bytes,
    *,
    connector_id: str,
    source_id: str,
    ts: int,
    signature: str,
    body: bytes,
    motion: float = 0.0,
    now: datetime | None = None,
) -> Rejection | None:
    expected = frame_signature(
        key, connector_id=connector_id, source_id=source_id, ts=ts, body=body, motion=motion
    )
    if not hmac.compare_digest(expected, signature):
        return Rejection.BAD_SIGNATURE
    drift = ts - epoch(now)
    if drift > MAX_SKEW_SECONDS:
        return Rejection.NOT_YET_VALID
    if -drift > MAX_SKEW_SECONDS:
        return Rejection.EXPIRED
    return None


__all__ = [
    "CLIP_HEADER_DURATION",
    "CLIP_HEADER_EVENT",
    "CommandKeyEntry",
    "DeviceKeyEntry",
    "DeviceKeysReply",
    "DeviceKeysRequest",
    "MAX_CLIP_BYTES",
    "MAX_KEYS_PAGE",
    "clip_signature_for_digest",
    "unwrap_device_key",
    "verify_clip_header",
    "wrap_device_key",
    "CommandPoll",
    "DiscoveredItem",
    "DiscoveryPoll",
    "DiscoveryPollReply",
    "DiscoveryReceipt",
    "DiscoveryRequest",
    "DiscoveryResults",
    "MAX_DISCOVERY_LISTEN_SECONDS",
    "MAX_DISCOVERY_REQUESTS",
    "MAX_DISCOVERY_RESULTS",
    "CommandPollReply",
    "FRAME_HEADER_CONNECTOR",
    "FRAME_HEADER_MOTION",
    "FRAME_HEADER_SHA256",
    "FRAME_HEADER_SIGNATURE",
    "FRAME_HEADER_SOURCE",
    "FRAME_HEADER_TS",
    "MAX_FRAME_BYTES",
    "MAX_POLL_COMMANDS",
    "MAX_STATE_BATCH",
    "RelayedCommand",
    "StateBatch",
    "StateReceipt",
    "StateUpload",
    "frame_signature",
    "frame_signature_for_digest",
    "sign_request",
    "verify_frame",
    "verify_frame_header",
    "verify_request",
    "verify_response",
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
