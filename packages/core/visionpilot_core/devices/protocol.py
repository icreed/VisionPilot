"""Signed command and report protocol shared by the platform and (cross-tested) firmware.

Everything on the wire is canonical JSON: keys sorted, no whitespace, UTF-8. The signature is
HMAC-SHA256 with the per-device key over the canonical JSON of every field except the signature
itself, hex encoded. Ed25519 with a platform key is the planned upgrade (SECURITY.md); the
envelope shape does not change when it lands.

Replay protection has three layers, matching what a constrained device can do:

- ``expires_at`` bounds how long a captured command stays usable.
- A bounded window of recently seen nonces (:class:`NonceWindow`) rejects exact replays.
- ``command_id`` makes a legitimate re-send idempotent: same command, same ack, no second
  actuation. That is a different mechanism from the nonce on purpose, since a retry must carry
  a fresh nonce and signature but keep its ``command_id``.

Verification returns a reason string and never raises on attacker-controlled input, so a
malformed message cannot crash the consumer.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from collections import OrderedDict
from datetime import UTC, datetime
from enum import Enum
from typing import Any, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_serializer

#: Default command lifetime. Short on purpose: a stale actuation command is dangerous.
DEFAULT_COMMAND_TTL_SECONDS = 30
#: Tolerated clock difference between device and cloud for reports.
MAX_REPORT_SKEW_SECONDS = 120
NONCE_WINDOW_SIZE = 256

M = TypeVar("M", bound=BaseModel)

ACTION_RELAY_SET = "relay.set"


class Rejection(str, Enum):
    """Why a message was refused. Safe to send back to a device, never reveals key material."""

    MALFORMED = "malformed"
    BAD_SIGNATURE = "bad_signature"
    EXPIRED = "expired"
    NOT_YET_VALID = "not_yet_valid"
    REPLAY = "replay"
    WRONG_DEVICE = "wrong_device"
    UNKNOWN_ACTION = "unknown_action"
    BAD_PARAMS = "bad_params"


class CommandParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: bool
    #: Seconds the output may stay on. Required when ``state`` is true. The device caps it
    #: again against its own limit.
    duration_s: int | None = Field(default=None, ge=1, le=86_400)


class CommandEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device_id: str
    command_id: str = Field(min_length=8, max_length=64)
    nonce: str = Field(min_length=8, max_length=64)
    issued_at: int
    expires_at: int
    action: str
    params: dict[str, Any]
    signature: str = ""


class AckMessage(BaseModel):
    """Device reply to a command. ``state`` is the relay state after acting."""

    model_config = ConfigDict(extra="forbid")

    device_id: str
    command_id: str
    status: Literal["accepted", "rejected"]
    state: bool | None = None
    reason: str | None = Field(default=None, max_length=200)
    ts: int
    signature: str = ""


class SensorReading(BaseModel):
    """One sensor input on a device. ``active`` means open (contact), triggered (motion, smoke)."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=40, pattern=r"^[A-Za-z0-9 _.\-]+$")
    kind: Literal["CONTACT", "MOTION", "SMOKE"]
    active: bool


class SafetyTimers(BaseModel):
    """Safety timers on the device, in whole seconds, as of the report."""

    model_config = ConfigDict(extra="forbid")

    #: Seconds until the max-on timer switches the output off (0 when off).
    on_remaining_s: int = Field(ge=0, le=86_400)
    #: Seconds left in the manual override lockout (0 when none).
    override_remaining_s: int = Field(ge=0, le=86_400)
    #: Seconds since the last valid cloud traffic. Compare with the link timeout.
    link_silent_s: int = Field(ge=0, le=10_000_000)


class StateReport(BaseModel):
    """State or heartbeat. The first valid one activates a pending device."""

    model_config = ConfigDict(extra="forbid")

    device_id: str
    relay_on: bool
    online: bool = True
    power_w: float | None = Field(default=None, ge=0, le=100_000)
    firmware_version: str | None = Field(default=None, max_length=40)
    uptime_s: int | None = Field(default=None, ge=0)
    rssi: int | None = Field(default=None, ge=-150, le=0)
    #: Manual override lockout active on the device.
    override: bool = False
    #: Sensor inputs wired to the device. Left out of the signed bytes while absent, so reports
    #: from existing firmware keep their signature.
    sensors: list[SensorReading] | None = Field(default=None, max_length=8)
    #: Safety timers, same rule: absent means not in the signed bytes.
    safety_timers: SafetyTimers | None = None
    ts: int
    signature: str = ""

    @model_serializer(mode="wrap")
    def _omit_absent_optionals(self, handler: Any) -> dict[str, Any]:
        data = handler(self)
        for key in ("sensors", "safety_timers"):
            if data.get(key) is None:
                data.pop(key, None)
        return data


# ------------------------------------------------------------------ canonical form


def canonical_json(data: dict[str, Any]) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def _unsigned(model: BaseModel) -> dict[str, Any]:
    body = model.model_dump(mode="json", exclude_none=False)
    body.pop("signature", None)
    return body


def sign_bytes(key: bytes, payload: bytes) -> str:
    return hmac.new(key, payload, hashlib.sha256).hexdigest()


def sign_message(key: bytes, message: M) -> M:
    """Return a copy of ``message`` with a valid signature."""
    signature = sign_bytes(key, canonical_json(_unsigned(message)))
    return message.model_copy(update={"signature": signature})


def signature_valid(key: bytes, message: BaseModel) -> bool:
    signature = getattr(message, "signature", "")
    if not isinstance(signature, str) or not signature:
        return False
    expected = sign_bytes(key, canonical_json(_unsigned(message)))
    return hmac.compare_digest(signature, expected)


def epoch(at: datetime | None = None) -> int:
    return int((at or datetime.now(UTC)).timestamp())


def new_nonce() -> str:
    return secrets.token_hex(12)


# ------------------------------------------------------------------ commands


def build_command(
    key: bytes,
    *,
    device_id: str,
    command_id: str,
    state: bool,
    duration_s: int | None,
    ttl_seconds: int = DEFAULT_COMMAND_TTL_SECONDS,
    now: datetime | None = None,
    nonce: str | None = None,
) -> CommandEnvelope:
    params = CommandParams(state=state, duration_s=duration_s if state else None)
    issued = epoch(now)
    envelope = CommandEnvelope(
        device_id=device_id,
        command_id=command_id,
        nonce=nonce or new_nonce(),
        issued_at=issued,
        expires_at=issued + ttl_seconds,
        action=ACTION_RELAY_SET,
        params=params.model_dump(mode="json"),
    )
    return sign_message(key, envelope)


class NonceWindow:
    """Bounded memory of recent nonces, the way a microcontroller would hold them."""

    def __init__(self, size: int = NONCE_WINDOW_SIZE) -> None:
        self._size = size
        self._seen: OrderedDict[str, None] = OrderedDict()

    def seen(self, nonce: str) -> bool:
        return nonce in self._seen

    def remember(self, nonce: str) -> None:
        self._seen[nonce] = None
        self._seen.move_to_end(nonce)
        while len(self._seen) > self._size:
            self._seen.popitem(last=False)


def parse_command(raw: bytes | str | dict[str, Any]) -> CommandEnvelope | None:
    try:
        data = json.loads(raw) if isinstance(raw, (bytes, str)) else raw
        return CommandEnvelope.model_validate(data)
    except (ValueError, ValidationError, TypeError):
        return None


def verify_command(
    key: bytes,
    envelope: CommandEnvelope,
    *,
    expected_device_id: str,
    nonces: NonceWindow | None = None,
    now: datetime | None = None,
) -> Rejection | None:
    """Check a command the way the device does. Returns ``None`` when it is acceptable.

    Order matters: the signature is checked first so an attacker cannot learn anything from
    the expiry or replay answers without a valid signature. A nonce is recorded only after
    every other check passes, so a rejected command cannot poison the window.
    """
    if not signature_valid(key, envelope):
        return Rejection.BAD_SIGNATURE
    if envelope.device_id != expected_device_id:
        return Rejection.WRONG_DEVICE
    current = epoch(now)
    if envelope.expires_at <= current:
        return Rejection.EXPIRED
    if envelope.issued_at > current + MAX_REPORT_SKEW_SECONDS:
        return Rejection.NOT_YET_VALID
    if envelope.action != ACTION_RELAY_SET:
        return Rejection.UNKNOWN_ACTION
    try:
        CommandParams.model_validate(envelope.params)
    except ValidationError:
        return Rejection.BAD_PARAMS
    if nonces is not None:
        if nonces.seen(envelope.nonce):
            return Rejection.REPLAY
        nonces.remember(envelope.nonce)
    return None


def command_params(envelope: CommandEnvelope) -> CommandParams:
    return CommandParams.model_validate(envelope.params)


# ------------------------------------------------------------------ device reports


def build_ack(
    key: bytes,
    *,
    device_id: str,
    command_id: str,
    accepted: bool,
    state: bool | None,
    reason: str | None = None,
    now: datetime | None = None,
) -> AckMessage:
    return sign_message(
        key,
        AckMessage(
            device_id=device_id,
            command_id=command_id,
            status="accepted" if accepted else "rejected",
            state=state,
            reason=reason,
            ts=epoch(now),
        ),
    )


def build_state_report(
    key: bytes,
    *,
    device_id: str,
    relay_on: bool,
    now: datetime | None = None,
    **extra: Any,
) -> StateReport:
    return sign_message(
        key, StateReport(device_id=device_id, relay_on=relay_on, ts=epoch(now), **extra)
    )


def parse_report(model: type[M], raw: bytes | str) -> M | None:
    try:
        return model.model_validate(json.loads(raw))
    except (ValueError, ValidationError, TypeError):
        return None


def verify_report(
    key: bytes,
    message: AckMessage | StateReport,
    *,
    expected_device_id: str,
    now: datetime | None = None,
) -> Rejection | None:
    """Verify a device-originated message: signature, identity, and freshness.

    The broker ACL already stops one device publishing as another; the signature covers a
    leaked broker credential, and the timestamp window limits replay of a captured report.
    """
    if not signature_valid(key, message):
        return Rejection.BAD_SIGNATURE
    if message.device_id != expected_device_id:
        return Rejection.WRONG_DEVICE
    current = now or datetime.now(UTC)
    drift = abs(message.ts - epoch(current))
    if drift > MAX_REPORT_SKEW_SECONDS:
        return Rejection.EXPIRED if message.ts < epoch(current) else Rejection.NOT_YET_VALID
    return None


def expiry_datetime(envelope: CommandEnvelope) -> datetime:
    return datetime.fromtimestamp(envelope.expires_at, UTC)


__all__ = [
    "ACTION_RELAY_SET",
    "AckMessage",
    "CommandEnvelope",
    "CommandParams",
    "DEFAULT_COMMAND_TTL_SECONDS",
    "NonceWindow",
    "Rejection",
    "SafetyTimers",
    "SensorReading",
    "StateReport",
    "build_ack",
    "build_command",
    "build_state_report",
    "canonical_json",
    "command_params",
    "expiry_datetime",
    "new_nonce",
    "parse_command",
    "parse_report",
    "sign_message",
    "signature_valid",
    "verify_command",
    "verify_report",
]
