"""Device platform service: provisioning, signed commands, report ingestion, presence.

Principles, each from docs/SECURITY.md and docs/HARDWARE.md:

- A command is a signed envelope. The cloud never assumes success: a command is ``ACKED`` only
  when the device acked with a matching state. No ack in time is ``EXPIRED`` (retryable with
  the same ``command_id``), a rejection or an offline device is ``FAILED`` (permanent).
- Offline devices fail commands. Nothing queues for later, because a stale actuation is worse
  than a missed one.
- Reports from devices are signed too. The broker ACL stops cross-device publishing, the
  signature covers a leaked broker credential, and the org in the topic must match the device.
- Secrets are shown once. Only a Mosquitto PBKDF2 hash of the broker password and an
  AES-GCM encrypted signing key are stored.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import os
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from visionpilot_core.actions.relay import RelayOutcome
from visionpilot_core.crypto import decrypt_secret, encrypt_secret, sha256_hex
from visionpilot_core.devices import command_keys as ck
from visionpilot_core.devices import protocol, topics
from visionpilot_core.devices.adapters import HttpSender, get_adapter
from visionpilot_core.devices.safety import (
    DeviceSafety,
    SafetyError,
    check_tier_prerequisites,
    resolve_duration,
)
from visionpilot_core.enums import ActionTier, CommandStatus, DeviceKind, DeviceStatus

from ..db import rowcount, session_scope
from ..models import Device, DeviceCommand, DeviceStateLog
from . import audit, connectors, rules_engine
from .device_certs import CertIssuer, IssuedCertificate, revoked_entry
from .flags import EvalContext, FlagService
from .mqtt import MqttTransport, MqttUnavailable

log = logging.getLogger(__name__)

FLAG_RELAY_ACTIONS = "feature.relay_actions"
FLAG_RELAY_KILL = "kill.relay_commands"
FLAG_CONNECTOR = "feature.connector"
FLAG_ED25519 = "feature.device_ed25519"
FLAG_KEY_PUSH = "feature.device_key_push"
#: A rotation command that is not confirmed within this time is abandoned and may be redone.
ROTATION_TIMEOUT = timedelta(hours=1)
#: Retries of a failed third-party auto-off, spaced by REVERT_RETRY_SECONDS times the attempt.
MAX_REVERT_ATTEMPTS = 5
REVERT_RETRY_SECONDS = 30

MOSQUITTO_PBKDF2_ITERATIONS = 101


class DeviceError(Exception):
    """A device operation was refused. The message is safe to show to the caller."""


# ------------------------------------------------------------------ credentials


def mosquitto_password_hash(password: str, *, salt: bytes | None = None) -> str:
    """PBKDF2-SHA512 in Mosquitto 2's ``$7$`` password-file format."""
    salt = salt or os.urandom(12)
    digest = hashlib.pbkdf2_hmac(
        "sha512", password.encode(), salt, MOSQUITTO_PBKDF2_ITERATIONS, dklen=64
    )
    return (
        f"$7${MOSQUITTO_PBKDF2_ITERATIONS}${base64.b64encode(salt).decode()}"
        f"${base64.b64encode(digest).decode()}"
    )


@dataclass(frozen=True, slots=True)
class IssuedCredentials:
    """Shown to the caller once. Never stored in this form."""

    device_id: str
    org_id: str
    mqtt_username: str
    mqtt_password: str
    signing_key: str
    broker_url: str
    command_topic: str
    publish_topics: list[str]
    #: Platform Ed25519 public key for commands. Present only when the device uses Ed25519.
    command_key_id: str | None = None
    command_public_key: str | None = None

    def as_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "deviceId": self.device_id,
            "orgId": self.org_id,
            "mqttUsername": self.mqtt_username,
            "mqttPassword": self.mqtt_password,
            "signingKey": self.signing_key,
            "brokerUrl": self.broker_url,
            "commandTopic": self.command_topic,
            "publishTopics": self.publish_topics,
        }
        if self.command_key_id and self.command_public_key:
            data["commandKeyId"] = self.command_key_id
            data["commandPublicKey"] = self.command_public_key
        return data


def _clear_rotation_state(device: Device) -> None:
    device.pending_signing_key_encrypted = None
    device.pending_signing_key_id = None
    device.pending_command_key_id = None
    device.pending_command_public_key = None
    device.pending_command_private_encrypted = None
    device.pending_rotation_command_id = None
    device.pending_rotation_at = None


def _next_command_kid(device: Device) -> str:
    return f"ed{len(device.retired_command_key_ids) + (2 if device.command_key_id else 1)}"


def _issue_credentials(
    device: Device, broker_url: str, *, ed25519: bool = False
) -> IssuedCredentials:
    """New broker password and HMAC key. The device is given everything again, so any earlier
    rotation state is dropped. ``ed25519`` creates a command key when the device has none."""
    password = secrets.token_urlsafe(32)
    signing_key = secrets.token_hex(32)
    device.mqtt_password_hash = mosquitto_password_hash(password)
    device.signing_key_encrypted = encrypt_secret(signing_key)
    device.signing_key_id = None
    device.previous_signing_key_encrypted = None
    device.previous_signing_key_id = None
    device.previous_key_expires_at = None
    pending_key = device.pending_command_key_id
    _clear_rotation_state(device)
    if pending_key:
        device.retired_command_key_ids = [*device.retired_command_key_ids, pending_key]
    if ed25519 and not device.command_private_encrypted:
        seed, public = ck.generate_ed25519()
        device.command_key_id = _next_command_kid(device)
        device.command_public_key = public.hex()
        device.command_private_encrypted = encrypt_secret(seed.hex())
        device.command_alg = ck.ALG_ED25519
    command_key_id = device.command_key_id if device.command_alg == ck.ALG_ED25519 else None
    command_public_key = device.command_public_key if command_key_id else None
    return IssuedCredentials(
        command_key_id=command_key_id,
        command_public_key=command_public_key,
        device_id=device.id,
        org_id=device.org_id,
        mqtt_username=device.id,
        mqtt_password=password,
        signing_key=signing_key,
        broker_url=broker_url,
        command_topic=topics.cmd_topic(device.org_id, device.id),
        publish_topics=[
            topics.topic(device.org_id, device.id, leaf) for leaf in topics.DEVICE_PUBLISH_LEAVES
        ],
    )


def _signing_key(device: Device) -> bytes:
    if not device.signing_key_encrypted:
        raise DeviceError("Device has no credentials")
    return bytes.fromhex(decrypt_secret(device.signing_key_encrypted))


#: How long the previous key still verifies reports after a rotation.
KEY_OVERLAP = timedelta(hours=24)


def _aware_dt(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def previous_key_valid(device: Device, now: datetime | None = None) -> bool:
    expires = _aware_dt(device.previous_key_expires_at)
    return (
        device.previous_signing_key_encrypted is not None
        and expires is not None
        and expires > (now or datetime.now(UTC))
    )


def _verification_keys(device: Device) -> list[bytes]:
    """Current key first, then the previous one while the rotation overlap lasts."""
    keys = [_signing_key(device)]
    if device.previous_signing_key_encrypted and previous_key_valid(device):
        keys.append(bytes.fromhex(decrypt_secret(device.previous_signing_key_encrypted)))
    return keys


def hmac_key_set(device: Device, now: datetime | None = None) -> list[ck.HmacKey]:
    """Every HMAC key that may have signed a device report: current, previous (during its
    overlap) and a pushed key still waiting for its first signed report."""
    keys = [ck.HmacKey(device.signing_key_id, _signing_key(device))]
    if device.previous_signing_key_encrypted and previous_key_valid(device, now):
        keys.append(
            ck.HmacKey(
                device.previous_signing_key_id,
                bytes.fromhex(decrypt_secret(device.previous_signing_key_encrypted)),
            )
        )
    if device.pending_signing_key_encrypted and device.pending_signing_key_id:
        keys.append(
            ck.HmacKey(
                device.pending_signing_key_id,
                bytes.fromhex(decrypt_secret(device.pending_signing_key_encrypted)),
            )
        )
    return keys


def command_signing_args(device: Device) -> dict[str, Any]:
    """Keyword arguments for ``protocol.build_command``: Ed25519 once the device has
    acknowledged its public key, else HMAC (named by key id after a pushed rotation)."""
    if device.command_alg == ck.ALG_ED25519:
        if not device.command_private_encrypted or not device.command_key_id:
            raise DeviceError("Device command key is missing")
        return {
            "kid": device.command_key_id,
            "ed25519_seed": bytes.fromhex(decrypt_secret(device.command_private_encrypted)),
        }
    return {"kid": device.signing_key_id}


def promote_pending_signing_key(device: Device, *, now: datetime | None = None) -> None:
    """The device signed a report with the pushed key: it is current, the old key overlaps."""
    if not device.pending_signing_key_encrypted or not device.pending_signing_key_id:
        return
    stamp = now or datetime.now(UTC)
    device.previous_signing_key_encrypted = device.signing_key_encrypted
    device.previous_signing_key_id = device.signing_key_id
    device.previous_key_expires_at = stamp + KEY_OVERLAP
    device.signing_key_encrypted = device.pending_signing_key_encrypted
    device.signing_key_id = device.pending_signing_key_id
    device.key_version = device.key_version + 1
    device.pending_signing_key_encrypted = None
    device.pending_signing_key_id = None
    device.pending_rotation_command_id = None
    device.pending_rotation_at = None


def activate_pending_command_key(device: Device) -> None:
    """The device acknowledged the new Ed25519 public key: sign with it from now on."""
    if not device.pending_command_key_id or not device.pending_command_private_encrypted:
        return
    if device.command_key_id:
        device.retired_command_key_ids = [*device.retired_command_key_ids, device.command_key_id]
    device.command_key_id = device.pending_command_key_id
    device.command_public_key = device.pending_command_public_key
    device.command_private_encrypted = device.pending_command_private_encrypted
    device.command_alg = ck.ALG_ED25519
    device.pending_command_key_id = None
    device.pending_command_public_key = None
    device.pending_command_private_encrypted = None
    device.pending_rotation_command_id = None
    device.pending_rotation_at = None


def rotate_signing_key(device: Device, *, now: datetime | None = None) -> str:
    """Issue a new signing key. The old one keeps verifying reports for ``KEY_OVERLAP``.

    Returns the new key in hex. The caller shows it once and must never log it.
    """
    if not device.signing_key_encrypted:
        raise DeviceError("Device has no credentials")
    stamp = now or datetime.now(UTC)
    new_key = secrets.token_hex(32)
    device.previous_signing_key_encrypted = device.signing_key_encrypted
    device.previous_signing_key_id = device.signing_key_id
    device.previous_key_expires_at = stamp + KEY_OVERLAP
    device.signing_key_encrypted = encrypt_secret(new_key)
    # The manual path hands the key over out of band, with no key id, so any pushed
    # rotation that was still waiting is abandoned.
    device.signing_key_id = None
    _clear_rotation_state(device)
    device.key_version = device.key_version + 1
    return new_key


# ------------------------------------------------------------------ registry operations


async def load_device(session: AsyncSession, org_id: str, device_id: str) -> Device | None:
    """Org scoped in the query, never checked afterwards."""
    return (
        await session.execute(
            sa.select(Device).where(Device.id == device_id, Device.org_id == org_id)
        )
    ).scalar_one_or_none()


def validate_adapter_registration(kind: DeviceKind, address: str, config: dict[str, Any]) -> None:
    adapter = get_adapter(kind)
    if adapter is None:
        raise DeviceError(f"{kind.value} devices are driven by the signed MQTT protocol")
    from visionpilot_core.devices.adapters import AdapterConfigError

    try:
        adapter.validate_config(address, config)
    except AdapterConfigError as exc:
        raise DeviceError(str(exc)) from exc


async def start_provisioning(
    session: AsyncSession, device: Device, *, ttl_seconds: int
) -> tuple[str, datetime]:
    """Issue a one-time claim token. Only its hash is stored."""
    if device.kind is not DeviceKind.RELAY:
        raise DeviceError("Only own relay devices are provisioned")
    if device.status is DeviceStatus.REVOKED:
        raise DeviceError("Device is revoked")
    token = "vpt_" + secrets.token_urlsafe(32)
    device.provisioning_token_hash = sha256_hex(token)
    device.provisioning_expires_at = datetime.now(UTC) + timedelta(seconds=ttl_seconds)
    await session.flush()
    return token, device.provisioning_expires_at


async def claim_device(
    session: AsyncSession,
    token: str,
    *,
    broker_url: str,
    allowed: Callable[[Device], Awaitable[bool]] | None = None,
    ed25519: Callable[[Device], Awaitable[bool]] | None = None,
) -> IssuedCredentials | None:
    """Exchange a claim token for credentials, once. ``None`` for any invalid token.

    The same answer for unknown, used and expired tokens, so the endpoint reveals nothing.
    """
    device = (
        await session.execute(
            sa.select(Device).where(Device.provisioning_token_hash == sha256_hex(token))
        )
    ).scalar_one_or_none()
    if device is None or device.status is DeviceStatus.REVOKED:
        return None
    expires = device.provisioning_expires_at
    if expires is None:
        return None
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    if expires <= datetime.now(UTC):
        return None
    if allowed is not None and not await allowed(device):
        return None
    # Consume before issuing, in the same transaction.
    consumed = await session.execute(
        sa.update(Device)
        .where(Device.id == device.id, Device.provisioning_token_hash == sha256_hex(token))
        .values(provisioning_token_hash=None, provisioning_expires_at=None)
    )
    if rowcount(consumed) == 0:
        return None
    credentials = _issue_credentials(
        device, broker_url, ed25519=ed25519 is not None and await ed25519(device)
    )
    await audit.record(
        session,
        action="device.claimed",
        target_type="device",
        target_id=device.id,
        org_id=device.org_id,
    )
    return credentials


async def rotate_credentials(
    session: AsyncSession, device: Device, *, broker_url: str, ed25519: bool = False
) -> IssuedCredentials:
    if device.kind is not DeviceKind.RELAY:
        raise DeviceError("Only own relay devices have broker credentials")
    if device.status is DeviceStatus.REVOKED:
        raise DeviceError("Device is revoked")
    device.provisioning_token_hash = None
    device.provisioning_expires_at = None
    credentials = _issue_credentials(device, broker_url, ed25519=ed25519)
    _retire_certificate(device)
    _request_disconnect(device)
    # The old credentials are dead, so the device cannot be trusted as online until it
    # reconnects with the new ones.
    if device.status is DeviceStatus.ONLINE:
        device.status = DeviceStatus.OFFLINE
    await session.flush()
    return credentials


def _request_disconnect(device: Device) -> None:
    """Ask the broker sync to close the live connection. The version tells it which request."""
    device.mqtt_disconnect_pending = True
    # An SQL expression, so two concurrent writers each add one instead of writing the same value.
    device.mqtt_disconnect_version = sa.func.coalesce(Device.mqtt_disconnect_version, 0) + 1


def _retire_certificate(device: Device) -> None:
    """Move the current certificate's serial to the revoked list (the CRL source)."""
    if device.mqtt_cert_serial:
        device.mqtt_revoked_cert_serials = [
            *device.mqtt_revoked_cert_serials,
            revoked_entry(device.mqtt_cert_serial, device.mqtt_cert_expires_at),
        ]
    device.mqtt_cert_serial = None
    device.mqtt_cert_fingerprint = None
    device.mqtt_cert_expires_at = None


@dataclass(frozen=True, slots=True)
class IssuedCertCredentials:
    """Shown once. The private key is not stored."""

    device_id: str
    org_id: str
    certificate: IssuedCertificate
    signing_key: str | None
    broker_url: str
    command_topic: str
    publish_topics: list[str]

    def as_dict(self) -> dict[str, Any]:
        return {
            "deviceId": self.device_id,
            "orgId": self.org_id,
            "mqttUsername": self.device_id,
            "certificate": self.certificate.certificate_pem,
            "privateKey": self.certificate.private_key_pem,
            "caCertificate": self.certificate.ca_pem,
            "fingerprint": self.certificate.fingerprint,
            "serial": self.certificate.serial,
            "expiresAt": self.certificate.expires_at.isoformat(),
            "signingKey": self.signing_key,
            "brokerUrl": self.broker_url,
            "commandTopic": self.command_topic,
            "publishTopics": self.publish_topics,
        }


async def issue_certificate(
    session: AsyncSession, device: Device, issuer: CertIssuer, *, broker_url: str
) -> IssuedCertCredentials:
    """Issue a client certificate, replacing any earlier certificate or password.

    Stores the fingerprint, serial and expiry only. The replaced credential is revoked: its
    serial goes to the CRL and the live connection is closed by the broker sync.
    """
    if device.kind is not DeviceKind.RELAY:
        raise DeviceError("Only own relay devices have broker credentials")
    if device.status is DeviceStatus.REVOKED:
        raise DeviceError("Device is revoked")
    issued = issuer.issue(device.id)
    _retire_certificate(device)
    device.provisioning_token_hash = None
    device.provisioning_expires_at = None
    device.mqtt_password_hash = None
    device.mqtt_cert_fingerprint = issued.fingerprint
    device.mqtt_cert_serial = issued.serial
    device.mqtt_cert_expires_at = issued.expires_at
    _request_disconnect(device)
    signing_key: str | None = None
    if not device.signing_key_encrypted:
        signing_key = secrets.token_hex(32)
        device.signing_key_encrypted = encrypt_secret(signing_key)
    if device.status is DeviceStatus.ONLINE:
        device.status = DeviceStatus.OFFLINE
    await session.flush()
    return IssuedCertCredentials(
        device_id=device.id,
        org_id=device.org_id,
        certificate=issued,
        signing_key=signing_key,
        broker_url=broker_url,
        command_topic=topics.cmd_topic(device.org_id, device.id),
        publish_topics=[
            topics.topic(device.org_id, device.id, leaf) for leaf in topics.DEVICE_PUBLISH_LEAVES
        ],
    )


async def fail_open_commands(session: AsyncSession, device_id: str, reason: str) -> list[str]:
    ids = (
        (
            await session.execute(
                sa.select(DeviceCommand.command_id).where(
                    DeviceCommand.device_id == device_id,
                    DeviceCommand.status.in_([CommandStatus.PENDING, CommandStatus.SENT]),
                )
            )
        )
        .scalars()
        .all()
    )
    if ids:
        await session.execute(
            sa.update(DeviceCommand)
            .where(DeviceCommand.command_id.in_(ids))
            .values(status=CommandStatus.FAILED, error=reason[:500])
        )
    return list(ids)


async def revoke_device(session: AsyncSession, device: Device) -> list[str]:
    """Wipe credentials, stop commands. Returns the command ids that were failed.

    The broker follows through the broker sync: the ACL entry and password disappear, the
    certificate serial goes into the CRL, and ``mqtt_disconnect_pending`` makes the sync close
    the live connection once the files are reloaded.
    """
    device.status = DeviceStatus.REVOKED
    device.revoked_at = datetime.now(UTC)
    device.mqtt_password_hash = None
    _retire_certificate(device)
    if device.kind is DeviceKind.RELAY:
        _request_disconnect(device)
    device.signing_key_encrypted = None
    device.previous_signing_key_encrypted = None
    device.previous_key_expires_at = None
    device.command_private_encrypted = None
    device.command_public_key = None
    _clear_rotation_state(device)
    device.secret_encrypted = None
    device.provisioning_token_hash = None
    device.provisioning_expires_at = None
    failed = await fail_open_commands(session, device.id, "Device revoked")
    await session.execute(
        sa.update(DeviceCommand).where(DeviceCommand.device_id == device.id).values(revert_at=None)
    )
    await session.flush()
    return failed


def device_safety(device: Device) -> DeviceSafety:
    return DeviceSafety(
        fail_safe_configured=device.fail_safe_configured,
        max_on_seconds=device.max_on_seconds,
        requires_confirmation=device.requires_confirmation,
        revoked=device.status is DeviceStatus.REVOKED,
    )


async def validate_relay_action_config(
    session: AsyncSession, org_id: str, config: dict[str, Any]
) -> Device:
    """Called when a RELAY trigger action is saved. Raises :class:`DeviceError`.

    A PHYSICAL action cannot be attached to a device that has no fail-safe state, or to one
    that belongs to another organisation (reported as not found).
    """
    device = await load_device(session, org_id, str(config.get("deviceId") or ""))
    if device is None:
        raise DeviceError("Device not found")
    try:
        check_tier_prerequisites(ActionTier.PHYSICAL, device_safety(device))
    except SafetyError as exc:
        raise DeviceError(str(exc)) from exc
    return device


async def device_requires_confirmation(session: AsyncSession, org_id: str, device_id: str) -> bool:
    """Used by the orchestrator when planning. An unknown device asks for confirmation, which
    is the safe direction; dispatch will then fail it permanently."""
    value = (
        await session.execute(
            sa.select(Device.requires_confirmation).where(
                Device.id == device_id, Device.org_id == org_id
            )
        )
    ).scalar_one_or_none()
    return True if value is None else bool(value)


@dataclass(frozen=True, slots=True)
class DeviceStateView:
    online: bool
    on: bool | None
    reported_at: datetime | None


async def get_device_state(
    session: AsyncSession, org_id: str, device_id: str
) -> DeviceStateView | None:
    """Latest known state, for use as a trigger condition ("only if the siren is off")."""
    device = await load_device(session, org_id, device_id)
    if device is None:
        return None
    return DeviceStateView(
        online=device.status is DeviceStatus.ONLINE,
        on=device.last_state_on,
        reported_at=device.last_state_at,
    )


# ------------------------------------------------------------------ service


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


@dataclass(frozen=True, slots=True)
class _ThirdPartyCall:
    """Plain values for one outbound third-party command, so no ORM object or session is held."""

    org_id: str
    device_id: str
    command_id: str
    kind: DeviceKind
    address: str
    config: dict[str, Any]
    secret_encrypted: str | None
    state: bool
    duration: int | None


def due_revert_query(now: datetime) -> sa.Select:
    """Commands whose auto-off is due, locked so replicas never take the same row.

    ``FOR UPDATE SKIP LOCKED`` makes a second replica skip rows another one is already moving
    forward. The row lock lasts until the sweep's transaction commits, which is after the lease
    (``revert_at``) has been pushed out. SQLite has no row locks and drops the clause, which is
    safe because SQLite means a single process.
    """
    return (
        sa.select(DeviceCommand)
        .where(
            DeviceCommand.revert_at.is_not(None),
            DeviceCommand.revert_at <= now,
            DeviceCommand.status == CommandStatus.ACKED,
        )
        .order_by(DeviceCommand.revert_at.asc())
        .limit(200)
        .with_for_update(skip_locked=True)
    )


OfflineNotifier = Callable[[str, dict[str, str]], Awaitable[Any]]

FLAG_THIRD_PARTY_RATE = "feature.third_party_rate_limits"
FLAG_OFFLINE_NOTIFY = "feature.device_offline_notifications"
FLAG_COMMAND_ALERTS = "feature.device_command_alerts"
#: Defaults for third-party on-commands. A device's config may lower or raise them with
#: ``maxOnPerMinute`` and ``maxOnPerHour`` (integers from 1 to 600).
DEFAULT_ON_PER_MINUTE = 6
DEFAULT_ON_PER_HOUR = 60


def _rate_limit(config: dict[str, Any], key: str, default: int) -> int:
    value = config.get(key)
    if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 600:
        return value
    return default


async def third_party_rate_exceeded(
    session: AsyncSession, device: Device, now: datetime, *, exclude_command_id: str
) -> str | None:
    """Reason when this device already took its quota of on-commands, else ``None``.

    Counts stored commands, so the limit survives restarts. The caller holds a lock on the device
    row until its own command is stored, which serializes replicas. Commands that failed before
    reaching the device do not count.
    """
    config = dict(device.config or {})
    for window, key, default, label in (
        (60, "maxOnPerMinute", DEFAULT_ON_PER_MINUTE, "minute"),
        (3600, "maxOnPerHour", DEFAULT_ON_PER_HOUR, "hour"),
    ):
        limit = _rate_limit(config, key, default)
        used = (
            await session.execute(
                sa.select(sa.func.count())
                .select_from(DeviceCommand)
                .where(
                    DeviceCommand.device_id == device.id,
                    DeviceCommand.desired_state.is_(True),
                    DeviceCommand.status.in_((CommandStatus.SENT, CommandStatus.ACKED)),
                    DeviceCommand.created_at > now - timedelta(seconds=window),
                    DeviceCommand.command_id != exclude_command_id,
                )
            )
        ).scalar_one()
        if used >= limit:
            return f"Rate limit: at most {limit} on-commands per {label}"
    return None


@dataclass(frozen=True, slots=True)
class RotationStarted:
    command_id: str
    kind: str
    kid: str


class DeviceService:
    """Binds the transport, flags and adapters. One per process; implements ``RelayDispatcher``."""

    def __init__(
        self,
        transport: MqttTransport | None,
        flags: FlagService,
        *,
        http_sender: HttpSender | None = None,
        ack_timeout: float = 10.0,
        command_ttl: int = protocol.DEFAULT_COMMAND_TTL_SECONDS,
        heartbeat_seconds: int = 60,
        missed_heartbeats: int = 3,
        notifier: OfflineNotifier | None = None,
    ) -> None:
        self.transport = transport
        self.flags = flags
        self.http_sender = http_sender
        self.ack_timeout = ack_timeout
        self.command_ttl = command_ttl
        self.heartbeat_seconds = heartbeat_seconds
        self.missed_heartbeats = missed_heartbeats
        #: Sends the organisation a push message; wired to the push service in ``main``.
        self.notifier = notifier
        self._waiters: dict[str, asyncio.Event] = {}
        if transport is not None:
            transport.set_handler(self.handle_message)

    # ---------------------------------------------------------- flags

    async def relay_commands_allowed(self, session: AsyncSession, org_id: str) -> bool:
        ctx = EvalContext(org_id=org_id)
        # The kill switch is read uncached so an emergency stop applies on every replica at once.
        return await self.flags.is_enabled_uncached(
            session, FLAG_RELAY_KILL, ctx
        ) and await self.flags.is_enabled(session, FLAG_RELAY_ACTIONS, ctx)

    # ---------------------------------------------------------- RelayDispatcher

    async def dispatch(
        self,
        *,
        org_id: str,
        device_id: str,
        state: bool,
        duration_s: int | None,
        command_id: str,
        event_id: str | None,
        actor_id: str | None = None,
    ) -> RelayOutcome:
        """Send one command and wait for the device to confirm it."""
        try:
            return await self._dispatch(
                org_id=org_id,
                device_id=device_id,
                state=state,
                duration_s=duration_s,
                command_id=command_id,
                event_id=event_id,
                actor_id=actor_id,
            )
        except Exception as exc:  # noqa: BLE001 - never let a device fault escape the orchestrator
            log.exception("relay dispatch failed: %s", exc)
            return RelayOutcome(False, command_id, f"Internal error: {type(exc).__name__}", True)

    async def _dispatch(
        self,
        *,
        org_id: str,
        device_id: str,
        state: bool,
        duration_s: int | None,
        command_id: str,
        event_id: str | None,
        actor_id: str | None,
    ) -> RelayOutcome:
        async with session_scope() as session:
            # Turning off is always allowed: a kill switch must stop actuation, never leave an
            # output stuck on.
            if state and not await self.relay_commands_allowed(session, org_id):
                return RelayOutcome(False, command_id, "Relay commands are disabled", False)

            device = await load_device(session, org_id, device_id)
            if device is None:
                return RelayOutcome(False, command_id, "Device not found", False)
            try:
                if state:
                    check_tier_prerequisites(ActionTier.PHYSICAL, device_safety(device))
                duration = resolve_duration(state, duration_s, device.max_on_seconds)
            except SafetyError as exc:
                return RelayOutcome(False, command_id, str(exc), False)

            existing = (
                await session.execute(
                    sa.select(DeviceCommand).where(DeviceCommand.command_id == command_id)
                )
            ).scalar_one_or_none()
            if existing is not None:
                if existing.org_id != org_id or existing.device_id != device_id:
                    return RelayOutcome(False, command_id, "Command id conflict", False)
                if existing.status is CommandStatus.ACKED:
                    return RelayOutcome(True, command_id)
                if existing.status is CommandStatus.FAILED:
                    return RelayOutcome(False, command_id, existing.error or "Failed", False)

            if (
                state
                and existing is None
                and device.kind is not DeviceKind.RELAY
                and await self.flags.is_enabled(
                    session, FLAG_THIRD_PARTY_RATE, EvalContext(org_id=org_id)
                )
            ):
                # Row lock until this session commits the stored command, so two replicas
                # cannot both pass the count (a no-op on SQLite, which has one writer).
                await session.execute(
                    sa.select(Device.id).where(Device.id == device.id).with_for_update()
                )
                limited = await third_party_rate_exceeded(
                    session, device, datetime.now(UTC), exclude_command_id=command_id
                )
                if limited is not None:
                    await self._record_failure(
                        session,
                        existing,
                        device,
                        command_id,
                        state,
                        duration,
                        event_id,
                        actor_id,
                        limited,
                    )
                    await session.commit()
                    return RelayOutcome(False, command_id, limited, False)

            unavailable = self._unavailable_reason(device)
            if unavailable is not None:
                await self._record_failure(
                    session,
                    existing,
                    device,
                    command_id,
                    state,
                    duration,
                    event_id,
                    actor_id,
                    unavailable,
                )
                return RelayOutcome(False, command_id, unavailable, False)

            now = datetime.now(UTC)
            command = existing or DeviceCommand(
                org_id=org_id,
                device_id=device.id,
                command_id=command_id,
                desired_state=state,
                duration_s=duration,
                nonce="",
                expires_at=now,
                event_id=event_id,
                actor_id=actor_id,
            )
            if existing is not None:
                command.attempts += 1
            envelope = None
            via_connector = device.kind is DeviceKind.RELAY and device.connector_id is not None
            if via_connector and not await self.flags.is_enabled(
                session, FLAG_CONNECTOR, EvalContext(org_id=org_id)
            ):
                return RelayOutcome(False, command_id, "On-site connector is disabled", False)
            if device.kind is DeviceKind.RELAY:
                if self.transport is None and not via_connector:
                    return RelayOutcome(False, command_id, "MQTT is not configured", False)
                envelope = protocol.build_command(
                    _signing_key(device),
                    device_id=device.id,
                    command_id=command_id,
                    state=state,
                    duration_s=duration,
                    ttl_seconds=self.command_ttl,
                    now=now,
                    **command_signing_args(device),
                )
                command.nonce = envelope.nonce
                command.expires_at = protocol.expiry_datetime(envelope)
            else:
                command.nonce = protocol.new_nonce()
                command.expires_at = now + timedelta(seconds=self.command_ttl)
            command.status = CommandStatus.SENT
            command.error = None
            session.add(command)
            if via_connector and envelope is not None and device.connector_id is not None:
                # No cloud broker path: the connector fetches it by polling, then verifies it
                # again with the device key before forwarding.
                await connectors.enqueue_command(
                    session,
                    connector_id=device.connector_id,
                    org_id=org_id,
                    device_id=device.id,
                    command_id=command_id,
                    payload=protocol.canonical_json(envelope.model_dump(mode="json")),
                    expires_at=command.expires_at,
                )
            await session.commit()

            if envelope is None:
                # Everything the outbound call needs is copied out so the session, and its
                # pooled connection, are released before waiting on a slow third-party API.
                call = _ThirdPartyCall(
                    org_id=org_id,
                    device_id=device.id,
                    command_id=command_id,
                    kind=device.kind,
                    address=device.address,
                    config=dict(device.config or {}),
                    secret_encrypted=device.secret_encrypted,
                    state=state,
                    duration=duration,
                )
                third_party = call
            else:
                third_party = None
                event = self._waiters.setdefault(command_id, asyncio.Event())
                topic = topics.cmd_topic(device.org_id, device.id)
                if not via_connector:
                    assert self.transport is not None  # a cloud-broker relay needs MQTT
                    try:
                        await self.transport.publish(
                            topic,
                            protocol.canonical_json(envelope.model_dump(mode="json")),
                            qos=1,
                        )
                    except MqttUnavailable as exc:
                        self._waiters.pop(command_id, None)
                        command.status = CommandStatus.EXPIRED
                        command.error = f"Broker unavailable: {exc}"[:500]
                        await session.commit()
                        return RelayOutcome(False, command_id, "Message broker unavailable", True)

        if third_party is not None:
            return await self._drive_third_party(third_party)
        return await self._await_ack(command_id, event)

    def _unavailable_reason(self, device: Device) -> str | None:
        if device.status is DeviceStatus.REVOKED:
            return "Device is revoked"
        if device.status is DeviceStatus.UNPROVISIONED:
            return "Device has not been activated yet"
        if device.status is DeviceStatus.OFFLINE or device.status is DeviceStatus.ERROR:
            return "Device is offline"
        return None

    async def _record_failure(  # noqa: PLR0913
        self,
        session: AsyncSession,
        existing: DeviceCommand | None,
        device: Device,
        command_id: str,
        state: bool,
        duration: int | None,
        event_id: str | None,
        actor_id: str | None,
        reason: str,
    ) -> None:
        command = existing or DeviceCommand(
            org_id=device.org_id,
            device_id=device.id,
            command_id=command_id,
            desired_state=state,
            duration_s=duration,
            nonce="",
            expires_at=datetime.now(UTC),
            event_id=event_id,
            actor_id=actor_id,
        )
        command.status = CommandStatus.FAILED
        command.error = reason
        session.add(command)

    async def _await_ack(self, command_id: str, event: asyncio.Event) -> RelayOutcome:
        deadline = asyncio.get_running_loop().time() + self.ack_timeout
        try:
            while True:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    break
                try:
                    await asyncio.wait_for(event.wait(), timeout=min(remaining, 1.0))
                except TimeoutError:
                    pass
                # The DB is the source of truth. Another replica may have taken the ack.
                outcome = await self._outcome_from_db(command_id)
                if outcome is not None:
                    return outcome
        finally:
            self._waiters.pop(command_id, None)

        async with session_scope() as session:
            result = await session.execute(
                sa.update(DeviceCommand)
                .where(
                    DeviceCommand.command_id == command_id,
                    DeviceCommand.status == CommandStatus.SENT,
                )
                .values(status=CommandStatus.EXPIRED, error="No ack from device before timeout")
            )
        if rowcount(result) == 0:
            outcome = await self._outcome_from_db(command_id)
            if outcome is not None:
                return outcome
        else:
            await self._alert_command_timeout(command_id)
        return RelayOutcome(False, command_id, "No ack from device before timeout", True)

    async def _alert_command_timeout(self, command_id: str) -> None:
        """Audit entry plus a push message when a command got no ack (P1-03)."""
        try:
            async with session_scope() as session:
                row = (
                    await session.execute(
                        sa.select(DeviceCommand.org_id, DeviceCommand.device_id).where(
                            DeviceCommand.command_id == command_id
                        )
                    )
                ).one_or_none()
                if row is None:
                    return
                org_id, device_id = row
                ctx = EvalContext(org_id=org_id)
                if not await self.flags.is_enabled(session, FLAG_COMMAND_ALERTS, ctx):
                    return
                name = (
                    await session.execute(sa.select(Device.name).where(Device.id == device_id))
                ).scalar_one_or_none()
                await audit.record(
                    session,
                    action="device.command_timeout",
                    target_type="device",
                    target_id=device_id,
                    org_id=org_id,
                    metadata={"commandId": command_id},
                )
                await session.commit()
            if self.notifier is not None:
                await self.notifier(
                    org_id,
                    {
                        "title": "Device did not respond",
                        "body": f"{name or 'A device'} did not confirm a command.",
                        "url": "/devices",
                        "tag": f"timeout-{device_id}",
                    },
                )
        except Exception as exc:  # noqa: BLE001 - alerting must never change the command outcome
            log.warning("command timeout alert failed: %s", type(exc).__name__)

    async def _outcome_from_db(self, command_id: str) -> RelayOutcome | None:
        async with session_scope() as session:
            row = (
                await session.execute(
                    sa.select(DeviceCommand.status, DeviceCommand.error).where(
                        DeviceCommand.command_id == command_id
                    )
                )
            ).one_or_none()
        if row is None:
            return RelayOutcome(False, command_id, "Command vanished", False)
        status, error = row
        if status is CommandStatus.ACKED:
            return RelayOutcome(True, command_id)
        if status is CommandStatus.FAILED:
            return RelayOutcome(False, command_id, error or "Device rejected the command", False)
        return None

    async def _drive_third_party(self, call: _ThirdPartyCall) -> RelayOutcome:
        """Send to a third-party API with no database session open, then record the result.

        The HTTP call can take seconds. Holding a session across it would pin a pooled
        connection per in-flight command, so a slow vendor could exhaust the pool.
        """
        adapter = get_adapter(call.kind)
        result = None
        error: str | None = None
        if adapter is None or self.http_sender is None:
            error = "No adapter available for this device"
        else:
            secret = decrypt_secret(call.secret_encrypted) if call.secret_encrypted else None
            result = await adapter.set_state(
                self.http_sender, call.address, call.config, secret, call.state, call.duration
            )

        async with session_scope() as session:
            command = (
                await session.execute(
                    sa.select(DeviceCommand).where(DeviceCommand.command_id == call.command_id)
                )
            ).scalar_one()
            if result is None:
                command.status = CommandStatus.FAILED
                command.error = error
                return RelayOutcome(False, call.command_id, error, False)
            now = datetime.now(UTC)
            if result.ok:
                command.status = CommandStatus.ACKED
                command.acked_at = now
                # Third-party devices cannot be trusted to turn themselves off, so the platform
                # schedules the off command itself.
                command.revert_at = (
                    now + timedelta(seconds=call.duration) if call.state and call.duration else None
                )
                if not call.state:
                    await session.execute(
                        sa.update(DeviceCommand)
                        .where(DeviceCommand.device_id == call.device_id)
                        .values(revert_at=None)
                    )
                    command.revert_at = None
                await session.execute(
                    sa.update(Device)
                    .where(Device.id == call.device_id)
                    .values(last_state_on=call.state, last_state_at=now)
                )
                return RelayOutcome(True, call.command_id)

            command.status = CommandStatus.EXPIRED if result.retryable else CommandStatus.FAILED
            command.error = (result.error or "Device error")[:500]
            return RelayOutcome(False, call.command_id, command.error, result.retryable)

    # ---------------------------------------------------------- inbound

    async def handle_message(
        self, topic: str, payload: bytes, *, received_at: datetime | None = None
    ) -> None:
        """Handle a device message. ``received_at`` is the connector-attested receive time.

        A queued report relayed after an outage is judged against when the connector heard it,
        not when it reached the cloud. The device signature and the replay guard still apply.
        """
        parsed = topics.parse_topic(topic)
        if parsed is None:
            return
        try:
            async with session_scope() as session:
                device = await load_device(session, parsed.org_id, parsed.device_id)
                if (
                    device is None
                    or device.kind is not DeviceKind.RELAY
                    or device.status is DeviceStatus.REVOKED
                    or not device.signing_key_encrypted
                ):
                    log.warning("ignoring %s message for unknown or revoked device", parsed.leaf)
                    return
                if parsed.leaf == topics.LWT:
                    # The will is broker generated and cannot be signed. It can only move a
                    # device towards offline, which is the safe direction.
                    if payload.strip().lower() == b"offline":
                        await self.set_offline(session, device, "Last will received")
                    return
                keys = hmac_key_set(device)
                if parsed.leaf == topics.ACK:
                    ack = protocol.parse_report(protocol.AckMessage, payload)
                    if ack is None or all(
                        protocol.verify_report(
                            key, ack, expected_device_id=device.id, now=received_at
                        )
                        for key in protocol.report_candidates(keys, ack.kid)
                    ):
                        log.warning("rejected ack for %s", device.id)
                        return
                    if ack.command_id == device.pending_rotation_command_id:
                        await self._apply_rotation_ack(session, device, ack)
                        return
                    await self._apply_ack(session, device, ack)
                else:
                    report = protocol.parse_report(protocol.StateReport, payload)
                    if report is None or all(
                        protocol.verify_report(
                            key, report, expected_device_id=device.id, now=received_at
                        )
                        for key in protocol.report_candidates(keys, report.kid)
                    ):
                        log.warning("rejected %s report for %s", parsed.leaf, device.id)
                        return
                    if not await self._accept_report(session, device, report):
                        log.warning(
                            "dropped replayed %s report for %s", parsed.leaf, parsed.device_id
                        )
                        return
                    if report.kid and report.kid == device.pending_signing_key_id:
                        await self._confirm_pushed_key(session, device, report)
                    await self._apply_report(session, device, report)
        except Exception as exc:  # noqa: BLE001
            log.error("device message handling failed on %s: %s", topic, exc)

    # ---------------------------------------------------------- key rotation over the channel

    async def start_key_rotation(
        self,
        session: AsyncSession,
        device: Device,
        *,
        kind: str,
        actor_id: str | None,
    ) -> RotationStarted:
        """Push a new key to the device inside a signed ``key.rotate`` command.

        The command is signed with the key the device holds now, never with the new one, so a
        device accepts a key only from a sender it already trusts. ``hmac`` sends a new shared
        key sealed under the current one. ``ed25519`` sends the platform public key, which is
        not secret. Nothing changes on the platform side until the device confirms: an
        accepted ack for Ed25519, a report signed with the new key for HMAC. Until then the old
        key signs, and both keys verify what the device sends.
        """
        if kind not in ("hmac", "ed25519"):
            raise DeviceError("Unknown key kind")
        if device.kind is not DeviceKind.RELAY:
            raise DeviceError("Only own relay devices have signing keys")
        if device.status is DeviceStatus.REVOKED or not device.signing_key_encrypted:
            raise DeviceError("Device has no credentials")
        if device.status is not DeviceStatus.ONLINE:
            raise DeviceError("Device must be online to receive a new key")
        now = datetime.now(UTC)
        started = _aware_dt(device.pending_rotation_at)
        if device.pending_rotation_command_id and started and now - started < ROTATION_TIMEOUT:
            raise DeviceError("A key rotation is already in progress")
        pending_ed = device.pending_command_key_id
        if pending_ed:
            device.retired_command_key_ids = [*device.retired_command_key_ids, pending_ed]
        _clear_rotation_state(device)

        command_id = "rot-" + secrets.token_hex(12)
        nonce = protocol.new_nonce()
        if kind == "hmac":
            new_key = secrets.token_bytes(32)
            kid = f"k{device.key_version + 1}"
            params = protocol.RotateParams(
                alg=ck.ALG_HMAC,
                kid=kid,
                key=ck.seal_key(_signing_key(device), nonce, kid, new_key),
                skid=device.signing_key_id or "",
            )
            device.pending_signing_key_encrypted = encrypt_secret(new_key.hex())
            device.pending_signing_key_id = kid
        else:
            seed, public = ck.generate_ed25519()
            kid = _next_command_kid(device)
            params = protocol.RotateParams(alg=ck.ALG_ED25519, kid=kid, key=public.hex())
            device.pending_command_key_id = kid
            device.pending_command_public_key = public.hex()
            device.pending_command_private_encrypted = encrypt_secret(seed.hex())
        envelope = protocol.build_rotate_command(
            _signing_key(device),
            device_id=device.id,
            command_id=command_id,
            params=params,
            ttl_seconds=self.command_ttl,
            now=now,
            nonce=nonce,
            **command_signing_args(device),
        )
        device.pending_rotation_command_id = command_id
        device.pending_rotation_at = now
        payload = protocol.canonical_json(envelope.model_dump(mode="json"))
        via_connector = device.connector_id is not None
        if via_connector and device.connector_id is not None:
            await connectors.enqueue_command(
                session,
                connector_id=device.connector_id,
                org_id=device.org_id,
                device_id=device.id,
                command_id=command_id,
                payload=payload,
                expires_at=protocol.expiry_datetime(envelope),
            )
        elif self.transport is None:
            raise DeviceError("MQTT is not configured")
        await audit.record(
            session,
            action="device.key_rotation_started",
            target_type="device",
            target_id=device.id,
            org_id=device.org_id,
            actor_id=actor_id,
            metadata={"kind": kind, "kid": kid, "command_id": command_id},
        )
        await session.commit()
        if not via_connector:
            assert self.transport is not None
            try:
                await self.transport.publish(
                    topics.cmd_topic(device.org_id, device.id), payload, qos=1
                )
            except MqttUnavailable as exc:
                # Nothing reached the device: drop the pending key so a retry can start.
                if device.pending_command_key_id:
                    device.retired_command_key_ids = [
                        *device.retired_command_key_ids,
                        device.pending_command_key_id,
                    ]
                _clear_rotation_state(device)
                await session.commit()
                raise DeviceError(f"Broker unavailable: {exc}"[:200]) from exc
        return RotationStarted(command_id=command_id, kind=kind, kid=kid)

    async def _apply_rotation_ack(
        self, session: AsyncSession, device: Device, ack: protocol.AckMessage
    ) -> None:
        if ack.status != "accepted":
            kid = device.pending_command_key_id or device.pending_signing_key_id
            if device.pending_command_key_id:
                device.retired_command_key_ids = [
                    *device.retired_command_key_ids,
                    device.pending_command_key_id,
                ]
            _clear_rotation_state(device)
            await audit.record(
                session,
                action="device.key_rotation_failed",
                target_type="device",
                target_id=device.id,
                org_id=device.org_id,
                metadata={"kid": kid, "reason": (ack.reason or "")[:100]},
            )
            await session.commit()
            return
        if device.pending_command_key_id:
            kid = device.pending_command_key_id
            activate_pending_command_key(device)
            await audit.record(
                session,
                action="device.command_key_activated",
                target_type="device",
                target_id=device.id,
                org_id=device.org_id,
                metadata={"kid": kid},
            )
        # An HMAC rotation stays pending until a report signed with the new key arrives.
        await session.commit()

    async def _confirm_pushed_key(
        self, session: AsyncSession, device: Device, report: protocol.StateReport
    ) -> None:
        """First signed report with the pushed key id: the device runs the new key."""
        kid = device.pending_signing_key_id
        promote_pending_signing_key(device)
        await audit.record(
            session,
            action="device.key_rotation_confirmed",
            target_type="device",
            target_id=device.id,
            org_id=device.org_id,
            metadata={"kid": kid},
        )
        await session.commit()

    async def _apply_ack(
        self, session: AsyncSession, device: Device, ack: protocol.AckMessage
    ) -> None:
        command = (
            await session.execute(
                sa.select(DeviceCommand).where(
                    DeviceCommand.command_id == ack.command_id,
                    DeviceCommand.device_id == device.id,
                )
            )
        ).scalar_one_or_none()
        if command is None or command.status is not CommandStatus.SENT:
            # Late or duplicate ack: the first outcome stands.
            return
        if ack.status != "accepted":
            command.status = CommandStatus.FAILED
            command.error = f"Device rejected: {ack.reason or 'no reason given'}"[:500]
        elif ack.state is None or ack.state != command.desired_state:
            command.status = CommandStatus.FAILED
            command.error = "Device state does not match the request"
        else:
            command.status = CommandStatus.ACKED
            command.acked_at = datetime.now(UTC)
            command.error = None
        await session.commit()
        waiter = self._waiters.get(command.command_id)
        if waiter is not None:
            waiter.set()

    async def _accept_report(
        self, session: AsyncSession, device: Device, report: protocol.StateReport
    ) -> bool:
        """Record the report's timestamp and signature, refusing a replay.

        One conditional UPDATE decides, so two replicas handling the same captured message
        cannot both accept it. A report is accepted only if it is newer than the last accepted
        one, or the same second with a different signature (two genuine reports can share a
        second). An older report or an exact copy of the newest one is a replay. A copy of an
        earlier report from the same second as the newest remains possible.
        """
        result = await session.execute(
            sa.update(Device)
            .where(
                Device.id == device.id,
                sa.or_(
                    Device.last_report_ts.is_(None),
                    Device.last_report_ts < report.ts,
                    sa.and_(
                        Device.last_report_ts == report.ts,
                        Device.last_report_sig != report.signature,
                    ),
                ),
            )
            .values(last_report_ts=report.ts, last_report_sig=report.signature)
        )
        if rowcount(result) == 0:
            await session.rollback()
            return False
        return True

    async def _apply_report(
        self, session: AsyncSession, device: Device, report: protocol.StateReport
    ) -> None:
        now = datetime.now(UTC)
        previous_status = device.status
        previous_state = device.last_state_on
        if not report.online:
            await self.set_offline(session, device, "Device reported offline")
            return
        device.last_seen_at = now
        device.status = DeviceStatus.ONLINE
        if report.firmware_version:
            device.firmware_version = report.firmware_version
        device.last_state_on = report.relay_on
        device.last_power_w = report.power_w
        device.last_state_at = now

        changed = previous_state != report.relay_on or previous_status is not DeviceStatus.ONLINE
        if changed:
            session.add(
                DeviceStateLog(
                    device_id=device.id,
                    org_id=device.org_id,
                    reported_state=report.relay_on,
                    online=True,
                    power_w=report.power_w,
                    at=now,
                )
            )
        if report.sensors:
            # Same path for the cloud broker and the connector relay: both end in this method.
            try:
                async with session.begin_nested():
                    await rules_engine.ingest_sensor_readings(
                        session,
                        self.flags,
                        org_id=device.org_id,
                        device_id=device.id,
                        readings=report.sensors,
                        now=now,
                    )
            except Exception as exc:  # noqa: BLE001
                log.error("sensor readings from %s were not stored: %s", device.id, exc)
        if previous_status is DeviceStatus.UNPROVISIONED:
            await audit.record(
                session,
                action="device.activated",
                target_type="device",
                target_id=device.id,
                org_id=device.org_id,
            )
        await session.commit()

    async def set_offline(self, session: AsyncSession, device: Device, reason: str) -> None:
        if device.status is not DeviceStatus.ONLINE:
            return
        now = datetime.now(UTC)
        device.status = DeviceStatus.OFFLINE
        session.add(
            DeviceStateLog(
                device_id=device.id,
                org_id=device.org_id,
                reported_state=device.last_state_on,
                online=False,
                at=now,
            )
        )
        failed = await fail_open_commands(session, device.id, "Device went offline")
        # The alert: an audit entry that the notification layer and the console surface.
        await audit.record(
            session,
            action="device.offline",
            target_type="device",
            target_id=device.id,
            org_id=device.org_id,
            metadata={"reason": reason, "failedCommands": len(failed)},
        )
        org_id, name, device_id = device.org_id, device.name, device.id
        notify = await self.flags.is_enabled(
            session, FLAG_OFFLINE_NOTIFY, EvalContext(org_id=org_id)
        )
        await session.commit()
        for command_id in failed:
            waiter = self._waiters.get(command_id)
            if waiter is not None:
                waiter.set()
        if notify and self.notifier is not None:
            try:
                await self.notifier(
                    org_id,
                    {
                        "title": "Device offline",
                        "body": f"{name} went offline ({reason}).",
                        "url": "/devices",
                        "tag": f"offline-{device_id}",
                    },
                )
            except Exception as exc:  # noqa: BLE001 - a push failure must not undo the state change
                log.warning("offline notification failed: %s", type(exc).__name__)

    # ---------------------------------------------------------- sweeps

    async def mark_stale_devices(self) -> int:
        """Offline after ``missed_heartbeats`` silent intervals, in case the will was lost."""
        cutoff = datetime.now(UTC) - timedelta(
            seconds=self.heartbeat_seconds * self.missed_heartbeats
        )
        count = 0
        async with session_scope() as session:
            stale = (
                (
                    await session.execute(
                        sa.select(Device)
                        .where(
                            Device.kind == DeviceKind.RELAY,
                            Device.status == DeviceStatus.ONLINE,
                            Device.last_seen_at < cutoff,
                        )
                        .limit(500)
                    )
                )
                .scalars()
                .all()
            )
            for device in stale:
                await self.set_offline(session, device, "Missed heartbeats")
                count += 1
        return count

    async def revert_third_party(self) -> int:
        """Turn off third-party devices whose platform-side on-time has elapsed.

        ``revert_at`` is a lease, not a flag: it moves forward before the off command is sent
        and is cleared only when the off succeeds (``_drive_third_party``). A crash or a failed
        command therefore leaves the row due again. After ``MAX_REVERT_ATTEMPTS`` failures the
        row is released and an ``device.auto_off_failed`` audit entry is written as the alert.
        """
        now = datetime.now(UTC)
        async with session_scope() as session:
            due = (await session.execute(due_revert_query(now))).scalars().all()
            work: list[tuple[str, str, str, int, bool]] = []
            for command in due:
                command.attempts += 1
                tries = command.attempts - 1
                exhausted = tries > MAX_REVERT_ATTEMPTS
                if exhausted:
                    command.revert_at = None
                    command.error = "Auto-off failed after retries"
                    await audit.record(
                        session,
                        action="device.auto_off_failed",
                        target_type="device",
                        target_id=command.device_id,
                        org_id=command.org_id,
                        metadata={"command_id": command.command_id, "attempts": tries - 1},
                    )
                else:
                    command.revert_at = now + timedelta(seconds=REVERT_RETRY_SECONDS * tries)
                work.append(
                    (command.org_id, command.device_id, command.command_id, tries, exhausted)
                )
        reverted = 0
        for org_id, device_id, command_id, tries, exhausted in work:
            if exhausted:
                log.error("auto-off gave up for %s", device_id)
                continue
            outcome = await self.dispatch(
                org_id=org_id,
                device_id=device_id,
                state=False,
                duration_s=None,
                command_id=f"rev{tries}_{command_id}"[:64],
                event_id=None,
            )
            if outcome.ok:
                reverted += 1
            else:
                log.error("auto-off attempt %d failed for %s: %s", tries, device_id, outcome.error)
        return reverted
