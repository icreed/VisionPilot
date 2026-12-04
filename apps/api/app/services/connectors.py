"""On-site connector registration, heartbeat and revocation.

Flow: an admin registers a connector and gets a one-time token. The connector exchanges it once
for an HMAC signing key (shown once, stored AES-GCM encrypted). From then on it only makes
outbound calls: a signed heartbeat, answered with a signed reply that lists the LAN cameras it
must pull. Camera URLs travel only in that reply, never to cloud ingest.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TypeVar, cast

import sqlalchemy as sa
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from visionpilot_core import connector as proto
from visionpilot_core.crypto import (
    SecretDecryptionError,
    decrypt_secret,
    encrypt_secret,
    sha256_hex,
)
from visionpilot_core.devices import topics
from visionpilot_core.devices.protocol import Rejection
from visionpilot_core.enums import ConnectorStatus, DeviceStatus, SourceKind, SourceStatus
from visionpilot_core.onvif_discovery import MAX_FIELD
from visionpilot_core.onvif_discovery import _key as address_key

from ..config import get_settings
from ..models import CameraSource, Connector, ConnectorCommand, ConnectorDiscovery, Device
from . import audit
from . import devices as device_svc

#: How long a registration token stays valid.
REGISTRATION_TTL = timedelta(hours=24)


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def is_online(connector: Connector, now: datetime | None = None) -> bool:
    seen = _aware(connector.last_heartbeat_at)
    if connector.status is not ConnectorStatus.ACTIVE or seen is None:
        return False
    return (now or datetime.now(UTC)) - seen <= timedelta(seconds=proto.ONLINE_WINDOW_SECONDS)


async def load_connector(session: AsyncSession, org_id: str, connector_id: str) -> Connector | None:
    """Org scoped in the query, so another org's id looks like a missing one."""
    return (
        await session.execute(
            sa.select(Connector).where(Connector.id == connector_id, Connector.org_id == org_id)
        )
    ).scalar_one_or_none()


async def usable_connector(session: AsyncSession, org_id: str, connector_id: str) -> bool:
    connector = await load_connector(session, org_id, connector_id)
    return connector is not None and connector.status is not ConnectorStatus.REVOKED


async def register(session: AsyncSession, org_id: str, name: str) -> tuple[Connector, str]:
    token = secrets.token_urlsafe(32)
    connector = Connector(
        org_id=org_id,
        name=name,
        status=ConnectorStatus.PENDING,
        registration_token_hash=sha256_hex(token),
        registration_expires_at=datetime.now(UTC) + REGISTRATION_TTL,
        capabilities=[],
    )
    session.add(connector)
    await session.flush()
    return connector, token


async def claim(session: AsyncSession, token: str) -> tuple[Connector, str] | None:
    """Exchange the token for the signing key, once. ``None`` for any invalid token."""
    digest = sha256_hex(token)
    connector = (
        await session.execute(
            sa.select(Connector).where(Connector.registration_token_hash == digest)
        )
    ).scalar_one_or_none()
    if connector is None or connector.status is not ConnectorStatus.PENDING:
        return None
    expires = _aware(connector.registration_expires_at)
    if expires is None or expires <= datetime.now(UTC):
        return None
    key = secrets.token_hex(32)
    now = datetime.now(UTC)
    # The conditional UPDATE is the single-use guard: of two racing claims only one matches.
    result = cast(
        "CursorResult[tuple[()]]",
        await session.execute(
            sa.update(Connector)
            .where(Connector.id == connector.id, Connector.registration_token_hash == digest)
            .values(
                registration_token_hash=None,
                registration_expires_at=None,
                status=ConnectorStatus.ACTIVE,
                signing_key_encrypted=encrypt_secret(key, get_settings().CREDENTIAL_ENCRYPTION_KEY),
                claimed_at=now,
            )
        ),
    )
    if result.rowcount == 0:
        return None
    await audit.record(
        session,
        action="connector.claimed",
        target_type="connector",
        target_id=connector.id,
        org_id=connector.org_id,
    )
    return connector, key


def _key(connector: Connector) -> bytes | None:
    if connector.signing_key_encrypted is None:
        return None
    return bytes.fromhex(
        decrypt_secret(connector.signing_key_encrypted, get_settings().CREDENTIAL_ENCRYPTION_KEY)
    )


async def heartbeat(
    session: AsyncSession, beat: proto.ConnectorHeartbeat, *, now: datetime | None = None
) -> proto.HeartbeatReply | Rejection:
    """Verify a heartbeat, record it, and answer with the signed source assignment.

    The connector id is looked up unscoped by org because the caller is not a user; the org
    comes from the stored row. Unknown and revoked connectors return the same rejection as a
    bad signature.
    """
    connector = (
        await session.execute(sa.select(Connector).where(Connector.id == beat.connector_id))
    ).scalar_one_or_none()
    if connector is None or connector.status is not ConnectorStatus.ACTIVE:
        return Rejection.BAD_SIGNATURE
    key = _key(connector)
    if key is None:
        return Rejection.BAD_SIGNATURE
    rejection = proto.verify_heartbeat(key, beat, expected_connector_id=connector.id, now=now)
    if rejection is not None:
        return rejection
    stamp = now or datetime.now(UTC)
    # Strictly newer than the last accepted heartbeat, enforced atomically.
    result = cast(
        "CursorResult[tuple[()]]",
        await session.execute(
            sa.update(Connector)
            .where(Connector.id == connector.id, Connector.last_heartbeat_ts < beat.ts)
            .values(
                last_heartbeat_ts=beat.ts,
                last_heartbeat_at=stamp,
                version=beat.version,
                queue_depth=beat.queue_depth,
                capabilities=list(beat.capabilities),
            )
        ),
    )
    if result.rowcount == 0:
        return Rejection.REPLAY

    sources = (
        await session.execute(
            sa.select(CameraSource).where(
                CameraSource.connector_id == connector.id,
                CameraSource.org_id == connector.org_id,
                CameraSource.kind == SourceKind.CONNECTOR,
                CameraSource.status != SourceStatus.DISABLED,
            )
        )
    ).scalars()
    key_hex = get_settings().CREDENTIAL_ENCRYPTION_KEY
    assigned: list[proto.AssignedSource] = []
    for s in sources:
        try:
            url = decrypt_secret(s.encrypted_url, key_hex)
        except SecretDecryptionError:
            continue  # unreadable credential: leave the camera out rather than fail the beat
        assigned.append(
            proto.AssignedSource(
                source_id=s.id, url=url, sample_fps=s.sample_fps, burst_fps=s.burst_fps
            )
        )
    return proto.build_reply(
        key, connector_id=connector.id, request_ts=beat.ts, sources=assigned, now=now
    )


async def revoke(session: AsyncSession, connector: Connector) -> None:
    """Wipe the credential. Terminal. Sources keep their row but are no longer served."""
    connector.status = ConnectorStatus.REVOKED
    connector.signing_key_encrypted = None
    connector.registration_token_hash = None
    connector.registration_expires_at = None
    connector.revoked_at = datetime.now(UTC)
    await session.flush()


# ---------------------------------------------------------------- signed endpoints


_Signed = TypeVar(
    "_Signed",
    proto.CommandPoll,
    proto.StateBatch,
    proto.DeviceKeysRequest,
    proto.DiscoveryPoll,
    proto.DiscoveryResults,
)


@dataclass(frozen=True, slots=True)
class Authenticated:
    connector: Connector
    key: bytes


async def _authenticate(
    session: AsyncSession,
    request: _Signed,
    counter: sa.Column[int] | sa.orm.InstrumentedAttribute[int],
    *,
    now: datetime | None,
) -> Authenticated | Rejection:
    """Verify a signed connector request and advance its replay counter atomically.

    Unknown, pending and revoked connectors all return ``BAD_SIGNATURE``, so the endpoint is
    not an oracle for which ids exist.
    """
    connector = (
        await session.execute(sa.select(Connector).where(Connector.id == request.connector_id))
    ).scalar_one_or_none()
    if connector is None or connector.status is not ConnectorStatus.ACTIVE:
        return Rejection.BAD_SIGNATURE
    key = _key(connector)
    if key is None:
        return Rejection.BAD_SIGNATURE
    rejection = proto.verify_request(key, request, expected_connector_id=connector.id, now=now)
    if rejection is not None:
        return rejection
    result = cast(
        "CursorResult[tuple[()]]",
        await session.execute(
            sa.update(Connector)
            .where(Connector.id == connector.id, counter < request.ts)
            .values({counter.key: request.ts})
        ),
    )
    if result.rowcount == 0:
        return Rejection.REPLAY
    return Authenticated(connector, key)


async def enqueue_command(
    session: AsyncSession,
    *,
    connector_id: str,
    org_id: str,
    device_id: str,
    command_id: str,
    payload: bytes,
    expires_at: datetime,
) -> None:
    """Queue a signed envelope for the connector. A retry of the same command replaces it."""
    await session.execute(
        sa.delete(ConnectorCommand).where(ConnectorCommand.command_id == command_id)
    )
    session.add(
        ConnectorCommand(
            connector_id=connector_id,
            org_id=org_id,
            device_id=device_id,
            command_id=command_id,
            payload=payload.decode(),
            expires_at=expires_at,
        )
    )


async def poll_commands(
    session: AsyncSession, poll: proto.CommandPoll, *, now: datetime | None = None
) -> proto.CommandPollReply | Rejection:
    """Hand the connector its waiting commands, once each. Expired ones are never returned."""
    auth = await _authenticate(session, poll, Connector.last_poll_ts, now=now)
    if isinstance(auth, Rejection):
        return auth
    stamp = now or datetime.now(UTC)
    # Housekeeping bounded to this connector so the table does not grow without limit.
    await session.execute(
        sa.delete(ConnectorCommand).where(
            ConnectorCommand.connector_id == auth.connector.id,
            ConnectorCommand.expires_at < stamp - timedelta(hours=1),
        )
    )
    rows = (
        (
            await session.execute(
                sa.select(ConnectorCommand)
                .where(
                    ConnectorCommand.connector_id == auth.connector.id,
                    ConnectorCommand.delivered_at.is_(None),
                    ConnectorCommand.expires_at > stamp,
                )
                .order_by(ConnectorCommand.created_at, ConnectorCommand.id)
                .limit(proto.MAX_POLL_COMMANDS)
            )
        )
        .scalars()
        .all()
    )
    commands: list[proto.RelayedCommand] = []
    for row in rows:
        # Conditional update is the at-most-once guard when two polls race.
        claimed = cast(
            "CursorResult[tuple[()]]",
            await session.execute(
                sa.update(ConnectorCommand)
                .where(ConnectorCommand.id == row.id, ConnectorCommand.delivered_at.is_(None))
                .values(delivered_at=stamp)
            ),
        )
        if claimed.rowcount:
            commands.append(
                proto.RelayedCommand(
                    command_id=row.command_id, device_id=row.device_id, payload=row.payload
                )
            )
    reply = proto.CommandPollReply(
        connector_id=auth.connector.id,
        request_ts=poll.ts,
        ts=proto.epoch(now),
        commands=commands,
    )
    return proto.sign_message(auth.key, reply)


async def accept_state(
    session: AsyncSession, batch: proto.StateBatch, *, now: datetime | None = None
) -> tuple[proto.StateReceipt, list[proto.StateUpload]] | Rejection:
    """Verify a state batch and return the items the connector may speak for.

    An item is kept only when its topic is in this connector's org and names a device bound to
    this connector. The device's own signature is checked later by the device service, so a
    connector can relay state but cannot forge it.
    """
    auth = await _authenticate(session, batch, Connector.last_state_ts, now=now)
    if isinstance(auth, Rejection):
        return auth
    parsed = [(item, topics.parse_topic(item.topic)) for item in batch.items]
    ids = {p.device_id for _, p in parsed if p is not None and p.org_id == auth.connector.org_id}
    owned: set[str] = set()
    if ids:
        owned = set(
            (
                await session.execute(
                    sa.select(Device.id).where(
                        Device.id.in_(ids),
                        Device.org_id == auth.connector.org_id,
                        Device.connector_id == auth.connector.id,
                    )
                )
            )
            .scalars()
            .all()
        )
    allowed = [
        item
        for item, p in parsed
        if p is not None
        and p.org_id == auth.connector.org_id
        and p.device_id in owned
        and p.leaf in topics.DEVICE_PUBLISH_LEAVES
    ]
    receipt = proto.StateReceipt(
        connector_id=auth.connector.id,
        request_ts=batch.ts,
        ts=proto.epoch(now),
        accepted=len(allowed),
    )
    return proto.sign_message(auth.key, receipt), allowed


def _command_key_entries(device: Device) -> list[proto.CommandKeyEntry]:
    """Public keys the device accepts: the active one, and a pushed one awaiting its ack."""
    entries = []
    if device.command_key_id and device.command_public_key:
        entries.append(
            proto.CommandKeyEntry(kid=device.command_key_id, public_key=device.command_public_key)
        )
    if device.pending_command_key_id and device.pending_command_public_key:
        entries.append(
            proto.CommandKeyEntry(
                kid=device.pending_command_key_id, public_key=device.pending_command_public_key
            )
        )
    return entries


async def distribute_device_keys(
    session: AsyncSession, request: proto.DeviceKeysRequest, *, now: datetime | None = None
) -> proto.DeviceKeysReply | Rejection:
    """Seal the keys of the devices bound to this connector, one keyset page at a time.

    Only devices in the connector's own org and bound to it are included. Each key is sealed
    under a wrap key derived from this connector's signing key, so the reply is useless to any
    other party, and the reply is signed. Keys are never logged and the audit row records only
    how many were sent. During a rotation overlap the previous key is sent too, so the
    connector can verify commands in flight either way.
    """
    auth = await _authenticate(session, request, Connector.last_keys_ts, now=now)
    if isinstance(auth, Rejection):
        return auth
    connector = auth.connector
    rows = (
        (
            await session.execute(
                sa.select(Device)
                .where(
                    Device.org_id == connector.org_id,
                    Device.connector_id == connector.id,
                    Device.status != DeviceStatus.REVOKED,
                    Device.signing_key_encrypted.is_not(None),
                    Device.id > request.after,
                )
                .order_by(Device.id)
                .limit(proto.MAX_KEYS_PAGE + 1)
            )
        )
        .scalars()
        .all()
    )
    page = rows[: proto.MAX_KEYS_PAGE]
    stamp = now or datetime.now(UTC)
    entries: list[proto.DeviceKeyEntry] = []
    for device in page:
        assert device.signing_key_encrypted is not None
        try:
            current = bytes.fromhex(decrypt_secret(device.signing_key_encrypted))
            previous: bytes | None = None
            if device.previous_signing_key_encrypted and device_svc.previous_key_valid(
                device, stamp
            ):
                previous = bytes.fromhex(decrypt_secret(device.previous_signing_key_encrypted))
            pending: bytes | None = None
            if device.pending_signing_key_encrypted and device.pending_signing_key_id:
                pending = bytes.fromhex(decrypt_secret(device.pending_signing_key_encrypted))
        except SecretDecryptionError:
            continue  # unreadable key: leave the device out, the connector will not forward
        expires = _aware(device.previous_key_expires_at)
        entries.append(
            proto.DeviceKeyEntry(
                device_id=device.id,
                version=device.key_version,
                wrapped=proto.wrap_device_key(
                    auth.key,
                    current,
                    connector_id=connector.id,
                    device_id=device.id,
                    version=device.key_version,
                ),
                previous_wrapped=(
                    proto.wrap_device_key(
                        auth.key,
                        previous,
                        connector_id=connector.id,
                        device_id=device.id,
                        version=device.key_version,
                        slot="previous",
                    )
                    if previous is not None
                    else None
                ),
                previous_expires_at=int(expires.timestamp())
                if previous is not None and expires is not None
                else None,
                key_id=device.signing_key_id,
                previous_key_id=device.previous_signing_key_id if previous is not None else None,
                pending_wrapped=(
                    proto.wrap_device_key(
                        auth.key,
                        pending,
                        connector_id=connector.id,
                        device_id=device.id,
                        version=device.key_version,
                        slot="pending",
                    )
                    if pending is not None
                    else None
                ),
                pending_key_id=device.pending_signing_key_id if pending is not None else None,
                command_keys=_command_key_entries(device),
                require_ed25519=device.command_alg == "ed25519",
            )
        )
    await audit.record(
        session,
        action="connector.device_keys_distributed",
        target_type="connector",
        target_id=connector.id,
        org_id=connector.org_id,
        metadata={"count": len(entries)},
    )
    reply = proto.DeviceKeysReply(
        connector_id=connector.id,
        request_ts=request.ts,
        ts=proto.epoch(now),
        keys=entries,
        next_cursor=page[-1].id if len(rows) > proto.MAX_KEYS_PAGE and page else None,
    )
    return proto.sign_message(auth.key, reply)


async def frame_auth(
    session: AsyncSession, connector_id: str, source_id: str
) -> tuple[Connector, CameraSource, bytes] | None:
    """Connector, its camera and the signing key for a frame upload, or ``None``."""
    connector = (
        await session.execute(sa.select(Connector).where(Connector.id == connector_id))
    ).scalar_one_or_none()
    if connector is None or connector.status is not ConnectorStatus.ACTIVE:
        return None
    key = _key(connector)
    if key is None:
        return None
    source = (
        await session.execute(
            sa.select(CameraSource).where(
                CameraSource.id == source_id,
                CameraSource.org_id == connector.org_id,
                CameraSource.connector_id == connector.id,
                CameraSource.kind == SourceKind.CONNECTOR,
                CameraSource.status != SourceStatus.DISABLED,
            )
        )
    ).scalar_one_or_none()
    if source is None:
        return None
    return connector, source, key


# ---------------------------------------------------------------- ONVIF discovery relay

DISCOVERY_TTL = timedelta(minutes=10)
#: Finished scans are kept this long, then pruned by the sweep.
DISCOVERY_RESULT_RETENTION = timedelta(days=1)
#: Requests a connector may have outstanding at once. The cloud refuses a second scan meanwhile.
ACTIVE_DISCOVERY_STATES = ("pending", "delivered")


async def request_discovery(
    session: AsyncSession,
    connector: Connector,
    user_id: str | None,
    *,
    listen_seconds: int = 3,
    now: datetime | None = None,
) -> ConnectorDiscovery | None:
    """Queue a scan. ``None`` when the connector already has one pending or running."""
    stamp = now or datetime.now(UTC)
    await expire_discoveries(session, connector.id, now=stamp)
    active = (
        await session.execute(
            sa.select(ConnectorDiscovery.id)
            .where(
                ConnectorDiscovery.connector_id == connector.id,
                ConnectorDiscovery.status.in_(ACTIVE_DISCOVERY_STATES),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if active is not None:
        return None
    row = ConnectorDiscovery(
        org_id=connector.org_id,
        connector_id=connector.id,
        requested_by_id=user_id,
        listen_seconds=max(1, min(listen_seconds, proto.MAX_DISCOVERY_LISTEN_SECONDS)),
        expires_at=stamp + DISCOVERY_TTL,
    )
    session.add(row)
    await session.flush()
    return row


async def expire_discoveries(
    session: AsyncSession, connector_id: str | None = None, *, now: datetime | None = None
) -> int:
    stamp = now or datetime.now(UTC)
    stmt = (
        sa.update(ConnectorDiscovery)
        .where(
            ConnectorDiscovery.status.in_(ACTIVE_DISCOVERY_STATES),
            ConnectorDiscovery.expires_at < stamp,
        )
        .values(status="expired")
        .execution_options(synchronize_session=False)
    )
    if connector_id is not None:
        stmt = stmt.where(ConnectorDiscovery.connector_id == connector_id)
    return int(cast("CursorResult[tuple[()]]", await session.execute(stmt)).rowcount or 0)


async def poll_discovery(
    session: AsyncSession, poll: proto.DiscoveryPoll, *, now: datetime | None = None
) -> proto.DiscoveryPollReply | Rejection:
    """Hand over the scans this connector is owed, once each, in a signed reply."""
    auth = await _authenticate(session, poll, Connector.last_discovery_poll_ts, now=now)
    if isinstance(auth, Rejection):
        return auth
    stamp = now or datetime.now(UTC)
    await expire_discoveries(session, auth.connector.id, now=stamp)
    rows = (
        (
            await session.execute(
                sa.select(ConnectorDiscovery)
                .where(
                    ConnectorDiscovery.connector_id == auth.connector.id,
                    ConnectorDiscovery.org_id == auth.connector.org_id,
                    ConnectorDiscovery.status == "pending",
                )
                .order_by(ConnectorDiscovery.created_at, ConnectorDiscovery.id)
                .limit(proto.MAX_DISCOVERY_REQUESTS)
            )
        )
        .scalars()
        .all()
    )
    requests: list[proto.DiscoveryRequest] = []
    for row in rows:
        claimed = cast(
            "CursorResult[tuple[()]]",
            await session.execute(
                sa.update(ConnectorDiscovery)
                .where(ConnectorDiscovery.id == row.id, ConnectorDiscovery.status == "pending")
                .values(status="delivered", delivered_at=stamp)
                .execution_options(synchronize_session=False)
            ),
        )
        if claimed.rowcount:
            requests.append(
                proto.DiscoveryRequest(request_id=row.id, listen_seconds=row.listen_seconds)
            )
    reply = proto.DiscoveryPollReply(
        connector_id=auth.connector.id,
        request_ts=poll.ts,
        ts=proto.epoch(now),
        requests=requests,
    )
    return proto.sign_message(auth.key, reply)


def sanitize_discovered(items: list[proto.DiscoveredItem]) -> list[dict[str, object]]:
    """Re-validate what the connector reports. The cloud does not trust the list.

    Each entry must be an IP literal whose http(s) XAddrs point at that same address, the same
    rule the parser applies on the site, so a compromised connector cannot use discovery to
    smuggle other hosts into the console. Duplicates collapse, order is by address.
    """
    import ipaddress
    from urllib.parse import urlsplit

    clean: dict[str, dict[str, object]] = {}
    for item in items:
        try:
            address = str(ipaddress.ip_address(item.address))
        except ValueError:
            continue
        xaddrs: list[str] = []
        for candidate in item.xaddrs:
            try:
                parts = urlsplit(candidate)
                host = parts.hostname
                parts.port  # noqa: B018 - raises ValueError when malformed
                if (
                    parts.scheme in ("http", "https")
                    and not parts.username
                    and host
                    and ipaddress.ip_address(host) == ipaddress.ip_address(address)
                ):
                    xaddrs.append(candidate[:500])
            except ValueError:
                continue
        if not xaddrs:
            continue
        clean.setdefault(
            address,
            {
                "address": address,
                "xaddrs": xaddrs,
                "urn": (item.urn or None) and item.urn[:MAX_FIELD],
                "name": (item.name or None) and item.name[:MAX_FIELD],
                "hardware": (item.hardware or None) and item.hardware[:MAX_FIELD],
                "location": (item.location or None) and item.location[:MAX_FIELD],
            },
        )
    return sorted(clean.values(), key=lambda c: address_key(str(c["address"])))


async def accept_discovery_results(
    session: AsyncSession, results: proto.DiscoveryResults, *, now: datetime | None = None
) -> proto.DiscoveryReceipt | Rejection:
    auth = await _authenticate(session, results, Connector.last_discovery_ts, now=now)
    if isinstance(auth, Rejection):
        return auth
    stamp = now or datetime.now(UTC)
    row = (
        await session.execute(
            sa.select(ConnectorDiscovery).where(
                ConnectorDiscovery.id == results.request_id,
                ConnectorDiscovery.connector_id == auth.connector.id,
                ConnectorDiscovery.org_id == auth.connector.org_id,
            )
        )
    ).scalar_one_or_none()
    accepted = 0
    if row is not None:
        clean = sanitize_discovered(results.items)
        # Conditional update: only a scan still in flight takes results, and only once.
        done = cast(
            "CursorResult[tuple[()]]",
            await session.execute(
                sa.update(ConnectorDiscovery)
                .where(
                    ConnectorDiscovery.id == row.id,
                    ConnectorDiscovery.status == "delivered",
                    ConnectorDiscovery.expires_at >= stamp,
                )
                .values(
                    status="completed",
                    completed_at=stamp,
                    results=clean,
                    result_count=len(clean),
                )
                .execution_options(synchronize_session=False)
            ),
        )
        accepted = len(clean) if done.rowcount else 0
    receipt = proto.DiscoveryReceipt(
        connector_id=auth.connector.id,
        request_ts=results.ts,
        ts=proto.epoch(now),
        accepted=accepted,
    )
    return proto.sign_message(auth.key, receipt)


async def prune_discoveries(session: AsyncSession, *, now: datetime | None = None) -> int:
    """Delete finished or expired scans past retention. Expire stale active ones first."""
    stamp = now or datetime.now(UTC)
    await expire_discoveries(session, now=stamp)
    result = cast(
        "CursorResult[tuple[()]]",
        await session.execute(
            sa.delete(ConnectorDiscovery)
            .where(
                ConnectorDiscovery.status.in_(("completed", "expired")),
                ConnectorDiscovery.updated_at < stamp - DISCOVERY_RESULT_RETENTION,
            )
            .execution_options(synchronize_session=False)
        ),
    )
    return int(result.rowcount or 0)
