"""Customer API keys for ``/api/public/v1``.

Key format: ``vpk_<prefix>_<secret>`` where ``prefix`` is 8 hex characters (shown in lists so a
key can be recognised) and ``secret`` is 32 random bytes, url-safe. Only the SHA-256 of the whole
key is stored. The secret has 256 bits of entropy, so a fast hash cannot be brute forced and the
per-request check stays cheap. Lookup is by prefix, then the stored hash is compared in constant
time.
"""

from __future__ import annotations

import hmac
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from visionpilot_core.crypto import sha256_hex

from ..models import PublicApiKey

KEY_PREFIX = "vpk_"
SCOPES = ("events:read", "cameras:read")
#: ``last_used_at`` is written at most this often per key, so a busy integration does not turn
#: every request into a row update.
LAST_USED_GRANULARITY = timedelta(minutes=1)


def generate_key() -> tuple[str, str, str]:
    """Return ``(full_key, prefix, sha256)``. The full key is shown once and never stored."""
    prefix = secrets.token_hex(4)
    full = f"{KEY_PREFIX}{prefix}_{secrets.token_urlsafe(32)}"
    return full, prefix, sha256_hex(full)


def parse_prefix(presented: str) -> str | None:
    """The 8 hex character prefix of a well-formed key, else ``None``."""
    if not presented.startswith(KEY_PREFIX) or len(presented) < len(KEY_PREFIX) + 10:
        return None
    prefix = presented[len(KEY_PREFIX) : len(KEY_PREFIX) + 8]
    if presented[len(KEY_PREFIX) + 8] != "_":
        return None
    try:
        int(prefix, 16)
    except ValueError:
        return None
    return prefix


@dataclass(slots=True)
class KeyIdentity:
    key_id: str
    org_id: str
    scopes: frozenset[str]
    rate_limit_per_minute: int | None


async def authenticate(session: AsyncSession, presented: str) -> KeyIdentity | None:
    """Resolve a presented key, or ``None`` for unknown, malformed or revoked keys."""
    prefix = parse_prefix(presented)
    if prefix is None:
        return None
    digest = sha256_hex(presented)
    candidates = (
        (await session.execute(sa.select(PublicApiKey).where(PublicApiKey.key_prefix == prefix)))
        .scalars()
        .all()
    )
    match: PublicApiKey | None = None
    for row in candidates:
        # Every candidate is compared so timing does not depend on which one matched.
        if hmac.compare_digest(row.key_hash, digest):
            match = row
    if match is None or match.revoked_at is not None:
        return None
    now = datetime.now(UTC)
    last = match.last_used_at
    if last is not None and last.tzinfo is None:
        last = last.replace(tzinfo=UTC)
    if last is None or now - last >= LAST_USED_GRANULARITY:
        match.last_used_at = now
        await session.commit()
    return KeyIdentity(
        key_id=match.id,
        org_id=match.org_id,
        scopes=frozenset(str(s) for s in (match.scopes or [])),
        rate_limit_per_minute=match.rate_limit_per_minute,
    )
