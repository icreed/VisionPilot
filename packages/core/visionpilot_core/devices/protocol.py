"""Signed command and report protocol shared by the platform and (cross-tested) firmware.

Everything on the wire is canonical JSON: keys sorted, no whitespace, UTF-8. The signature is
HMAC-SHA256 with the per-device key over the canonical JSON of every field except the signature
itself, hex encoded. A command may instead carry ``alg`` and ``kid`` (inside the signed bytes)
and be signed with Ed25519 by the platform, or with a named HMAC key during a key rotation.
``alg`` and ``kid`` are left out of the wire form while absent, so envelopes from before key ids
existed keep their exact bytes and signatures. Verification accepts both schemes during the
migration, and refuses HMAC where Ed25519 is required (a downgrade).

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

from .command_keys import (
    ALG_ED25519,
    ALG_HMAC,
    DeviceKeyRing,
    HmacKey,
    UsedKey,
    VerifierKeys,
    ed25519_sign,
    ed25519_verify,
    valid_kid,
)

#: Default command lifetime. Short on purpose: a stale actuation command is dangerous.
DEFAULT_COMMAND_TTL_SECONDS = 30
#: Tolerated clock difference between device and cloud for reports.
MAX_REPORT_SKEW_SECONDS = 120
NONCE_WINDOW_SIZE = 256

M = TypeVar("M", bound=BaseModel)

ACTION_RELAY_SET = "relay.set"
#: Install a new signing key on the device. Only accepted through the signed channel.
ACTION_KEY_ROTATE = "key.rotate"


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
    #: The envelope names a key id the device does not hold (or has retired).
    UNKNOWN_KEY = "unknown_key"
    #: HMAC where the device requires Ed25519.
    DOWNGRADE = "downgrade"


class CommandParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: bool
    #: Seconds the output may stay on. Required when ``state`` is true. The device caps it
    #: again against its own limit.
    duration_s: int | None = Field(default=None, ge=1, le=86_400)


class RotateParams(BaseModel):
    """Parameters of ``key.rotate``.

    For ``hmac-sha256`` ``key`` is the new 32 byte key sealed under the key named by ``skid``
    (see ``seal_key``). For ``ed25519`` it is the new platform public key, which is not secret.
    """

    model_config = ConfigDict(extra="forbid")

    alg: Literal["hmac-sha256", "ed25519"]
    kid: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9_.\-]+$")
    key: str = Field(pattern=r"^[0-9a-f]{64}$")
    #: Id of the key that sealed ``key``. Empty means the legacy key without an id.
    skid: str = Field(default="", max_length=32, pattern=r"^[A-Za-z0-9_.\-]*$")


def _omit_none(data: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    for key in keys:
        if data.get(key) is None:
            data.pop(key, None)
    return data


class CommandEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device_id: str
    command_id: str = Field(min_length=8, max_length=64)
    nonce: str = Field(min_length=8, max_length=64)
    issued_at: int
    expires_at: int
    action: str
    params: dict[str, Any]
    #: Signature scheme and key id. Absent means the legacy HMAC command. Both are part of the
    #: signed bytes whenever present.
    alg: str | None = Field(default=None, max_length=20)
    kid: str | None = Field(default=None, max_length=32)
    signature: str = ""

    @model_serializer(mode="wrap")
    def _omit_absent_optionals(self, handler: Any) -> dict[str, Any]:
        return _omit_none(handler(self), ("alg", "kid"))


class AckMessage(BaseModel):
    """Device reply to a command. ``state`` is the relay state after acting."""

    model_config = ConfigDict(extra="forbid")

    device_id: str
    command_id: str
    status: Literal["accepted", "rejected"]
    state: bool | None = None
    reason: str | None = Field(default=None, max_length=200)
    ts: int
    #: Id of the HMAC key that signed this message. Absent for the legacy key.
    kid: str | None = Field(default=None, max_length=32)
    signature: str = ""

    @model_serializer(mode="wrap")
    def _omit_absent_optionals(self, handler: Any) -> dict[str, Any]:
        return _omit_none(handler(self), ("kid",))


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
    #: Id of the HMAC key that signed this report, same rule as on acks.
    kid: str | None = Field(default=None, max_length=32)
    signature: str = ""

    @model_serializer(mode="wrap")
    def _omit_absent_optionals(self, handler: Any) -> dict[str, Any]:
        return _omit_none(handler(self), ("sensors", "safety_timers", "kid"))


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


def _sign_envelope(
    envelope: CommandEnvelope,
    *,
    key: bytes | None,
    kid: str | None,
    ed25519_seed: bytes | None,
) -> CommandEnvelope:
    """Sign with Ed25519 when a seed is given, else HMAC (named by ``kid`` when one is given)."""
    if ed25519_seed is not None:
        if not kid:
            raise ValueError("an Ed25519 command needs a key id")
        envelope = envelope.model_copy(update={"alg": ALG_ED25519, "kid": kid})
        signature = ed25519_sign(ed25519_seed, canonical_json(_unsigned(envelope)))
        return envelope.model_copy(update={"signature": signature})
    if key is None:
        raise ValueError("no signing key")
    if kid:
        envelope = envelope.model_copy(update={"alg": ALG_HMAC, "kid": kid})
    return sign_message(key, envelope)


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
    kid: str | None = None,
    ed25519_seed: bytes | None = None,
) -> CommandEnvelope:
    """Build a signed relay command.

    Without ``kid`` and ``ed25519_seed`` this is the legacy HMAC command, byte for byte. With
    ``ed25519_seed`` the platform signs with Ed25519 and ``kid`` names the key. With only
    ``kid`` it is an HMAC command that names its key (used during a key rotation).
    """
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
    return _sign_envelope(envelope, key=key, kid=kid, ed25519_seed=ed25519_seed)


def build_rotate_command(
    key: bytes,
    *,
    device_id: str,
    command_id: str,
    params: RotateParams,
    ttl_seconds: int = DEFAULT_COMMAND_TTL_SECONDS,
    now: datetime | None = None,
    nonce: str | None = None,
    kid: str | None = None,
    ed25519_seed: bytes | None = None,
) -> CommandEnvelope:
    """Build a signed ``key.rotate`` command, signed by the CURRENT key (never the new one)."""
    issued = epoch(now)
    envelope = CommandEnvelope(
        device_id=device_id,
        command_id=command_id,
        nonce=nonce or new_nonce(),
        issued_at=issued,
        expires_at=issued + ttl_seconds,
        action=ACTION_KEY_ROTATE,
        params=params.model_dump(mode="json"),
    )
    return _sign_envelope(envelope, key=key, kid=kid, ed25519_seed=ed25519_seed)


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
        envelope = CommandEnvelope.model_validate(data)
    except (ValueError, ValidationError, TypeError):
        return None
    # An explicit null would be dropped from the signed bytes and so verify as a legacy
    # command. Refuse it, like the firmware does.
    if any(
        name in envelope.model_fields_set and getattr(envelope, name) is None
        for name in ("alg", "kid")
    ):
        return None
    return envelope


def _check_signature(
    keys: VerifierKeys, envelope: CommandEnvelope
) -> tuple[Rejection | None, UsedKey | None]:
    """Pick the key by ``alg`` and ``kid`` and check the signature. Policy checks come first
    because they depend on unauthenticated fields only and reveal nothing about key material."""
    alg, kid = envelope.alg, envelope.kid
    if alg is None:
        if kid is not None:
            return Rejection.MALFORMED, None
        if keys.require_ed25519:
            return Rejection.DOWNGRADE, None
        for candidate in keys.hmac:
            if signature_valid(candidate.key, envelope):
                return None, UsedKey(ALG_HMAC, candidate.kid)
        return Rejection.BAD_SIGNATURE, None
    if kid is None or not valid_kid(kid):
        return Rejection.MALFORMED, None
    if alg == ALG_HMAC:
        if keys.require_ed25519:
            return Rejection.DOWNGRADE, None
        named = [k for k in keys.hmac if k.kid == kid]
        if not named:
            return Rejection.UNKNOWN_KEY, None
        if signature_valid(named[0].key, envelope):
            return None, UsedKey(ALG_HMAC, kid)
        return Rejection.BAD_SIGNATURE, None
    if alg == ALG_ED25519:
        matched = [k for k in keys.ed25519 if k.kid == kid]
        if not matched:
            return Rejection.UNKNOWN_KEY, None
        if ed25519_verify(
            matched[0].public_key, canonical_json(_unsigned(envelope)), envelope.signature
        ):
            return None, UsedKey(ALG_ED25519, kid)
        return Rejection.BAD_SIGNATURE, None
    return Rejection.MALFORMED, None


def verify_command_detailed(
    key: bytes | VerifierKeys,
    envelope: CommandEnvelope,
    *,
    expected_device_id: str,
    nonces: NonceWindow | None = None,
    now: datetime | None = None,
) -> tuple[Rejection | None, UsedKey | None]:
    """Check a command the way the device does, and say which key verified it.

    Order matters: the signature is checked first so an attacker cannot learn anything from
    the expiry or replay answers without a valid signature. A nonce is recorded only after
    every other check passes, so a rejected command cannot poison the window. ``key`` is one
    legacy HMAC key or the full key set.
    """
    keys = VerifierKeys.legacy(key) if isinstance(key, bytes) else key
    rejection, used = _check_signature(keys, envelope)
    if rejection is not None:
        return rejection, None
    if envelope.device_id != expected_device_id:
        return Rejection.WRONG_DEVICE, None
    current = epoch(now)
    if envelope.expires_at <= current:
        return Rejection.EXPIRED, None
    if envelope.issued_at > current + MAX_REPORT_SKEW_SECONDS:
        return Rejection.NOT_YET_VALID, None
    if envelope.action == ACTION_RELAY_SET:
        params_model: type[BaseModel] = CommandParams
    elif envelope.action == ACTION_KEY_ROTATE:
        params_model = RotateParams
    else:
        return Rejection.UNKNOWN_ACTION, None
    try:
        params_model.model_validate(envelope.params)
    except ValidationError:
        return Rejection.BAD_PARAMS, None
    if nonces is not None:
        if nonces.seen(envelope.nonce):
            return Rejection.REPLAY, None
        nonces.remember(envelope.nonce)
    return None, used


def verify_command(
    key: bytes | VerifierKeys,
    envelope: CommandEnvelope,
    *,
    expected_device_id: str,
    nonces: NonceWindow | None = None,
    now: datetime | None = None,
) -> Rejection | None:
    """Same as :func:`verify_command_detailed`, returning only the verdict."""
    return verify_command_detailed(
        key, envelope, expected_device_id=expected_device_id, nonces=nonces, now=now
    )[0]


def process_command(
    ring: DeviceKeyRing,
    envelope: CommandEnvelope,
    *,
    expected_device_id: str,
    nonces: NonceWindow | None = None,
    now: datetime | None = None,
) -> Rejection | None:
    """What the firmware does with a command: verify, install a rotated key, retire old keys.

    A ``key.rotate`` is installed only if it verified, so a new key can arrive only through the
    signed channel. A key that cannot be installed (bad id, bad seal, conflicting duplicate)
    is ``bad_params``. Mirrors ``process_command`` in apps/firmware/src/protocol/messages.cpp.
    """
    rejection, used = verify_command_detailed(
        ring, envelope, expected_device_id=expected_device_id, nonces=nonces, now=now
    )
    if rejection is not None or used is None:
        return rejection
    if envelope.action == ACTION_KEY_ROTATE:
        rotate = rotate_params(envelope)
        if rotate.alg == ALG_ED25519:
            installed = ring.add_ed25519(rotate.kid, bytes.fromhex(rotate.key))
        else:
            new_key = ring.unseal_for_rotation(envelope.nonce, rotate.kid, rotate.key, rotate.skid)
            installed = new_key is not None and ring.add_hmac(rotate.kid, new_key)
        if not installed:
            return Rejection.BAD_PARAMS
    ring.note_verified(used)
    return None


def command_params(envelope: CommandEnvelope) -> CommandParams:
    return CommandParams.model_validate(envelope.params)


def rotate_params(envelope: CommandEnvelope) -> RotateParams:
    return RotateParams.model_validate(envelope.params)


def report_candidates(keys: list[HmacKey], kid: str | None) -> list[bytes]:
    """HMAC keys a device report may have been signed with.

    A report naming a ``kid`` can only be verified with that key. A report without one comes
    from a device that has not seen a rotation yet, so every held key is tried.
    """
    if kid is None:
        return [k.key for k in keys]
    return [k.key for k in keys if k.kid == kid]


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
    kid: str | None = None,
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
            kid=kid,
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
    "ACTION_KEY_ROTATE",
    "ACTION_RELAY_SET",
    "AckMessage",
    "CommandEnvelope",
    "CommandParams",
    "DEFAULT_COMMAND_TTL_SECONDS",
    "NonceWindow",
    "Rejection",
    "RotateParams",
    "SafetyTimers",
    "SensorReading",
    "StateReport",
    "build_ack",
    "build_command",
    "build_rotate_command",
    "build_state_report",
    "canonical_json",
    "command_params",
    "expiry_datetime",
    "new_nonce",
    "parse_command",
    "parse_report",
    "process_command",
    "report_candidates",
    "rotate_params",
    "sign_message",
    "signature_valid",
    "verify_command",
    "verify_command_detailed",
    "verify_report",
]
