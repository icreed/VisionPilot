"""On-site connector registration, heartbeat and revocation.

Flow: an admin registers a connector and gets a one-time token. The connector exchanges it once
for an HMAC signing key (shown once, stored AES-GCM encrypted). From then on it only makes
outbound calls: a signed heartbeat, answered with a signed reply that lists the LAN cameras it
must pull. Camera URLs travel only in that reply, never to cloud ingest.
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta
from typing import cast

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
from visionpilot_core.devices.protocol import Rejection
from visionpilot_core.enums import ConnectorStatus, SourceKind, SourceStatus

from ..config import get_settings
from ..models import CameraSource, Connector
from . import audit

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
