"""Password hashing, JWT access tokens, and refresh-token rotation."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import bcrypt
import jwt
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from visionpilot_core.crypto import generate_refresh_token, sha256_hex
from visionpilot_core.enums import PlatformRole, UserRole

from .config import get_settings
from .models import RefreshToken, User

log = logging.getLogger(__name__)

BCRYPT_ROUNDS = 12

#: Compared against when the account does not exist, so a missing user and a wrong password
#: take the same time. Skipping this leaks which addresses are registered via response timing.
_DUMMY_HASH = bcrypt.hashpw(b"timing-equaliser", bcrypt.gensalt(BCRYPT_ROUNDS))


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(BCRYPT_ROUNDS)).decode()


def verify_password(password: str, password_hash: str | None) -> bool:
    """Constant-ish time check that tolerates a missing hash.

    Passing ``None`` still performs a real bcrypt comparison against a dummy, which is what
    keeps the timing profile flat for unknown accounts.
    """
    candidate = password_hash.encode("utf-8") if password_hash is not None else _DUMMY_HASH
    try:
        matched = bcrypt.checkpw(password.encode("utf-8"), candidate)
    except ValueError:
        # Malformed stored hash. Treat as a failure, never as a pass.
        return False
    return matched and password_hash is not None


@dataclass(slots=True)
class TokenPair:
    access_token: str
    refresh_token: str
    expires_in: int


@dataclass(slots=True)
class AccessTokenClaims:
    """Decoded access token. Carries identity only — never authorisation decisions."""

    user_id: str
    org_id: str
    email: str
    role: UserRole
    platform_role: PlatformRole
    #: Set only on impersonation tokens: the support session id and the staff user behind it.
    impersonation_id: str | None = None
    actor_id: str | None = None


def create_impersonation_token(
    subject: User, *, session_id: str, actor_id: str, ttl_seconds: int
) -> str:
    """Short-lived access token for ``subject`` that names the staff user acting as them.

    No refresh token is issued. The ``imp`` claim is re-checked against the database on every
    request, so ending the session stops the token immediately.
    """
    settings = get_settings()
    now = datetime.now(UTC)
    payload: dict[str, Any] = {
        "sub": subject.id,
        "org": subject.org_id,
        "email": subject.email,
        "role": subject.role.value,
        "prole": subject.platform_role.value,
        "imp": session_id,
        "act": actor_id,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=ttl_seconds)).timestamp()),
    }
    return jwt.encode(payload, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)


def create_access_token(user: User) -> tuple[str, int]:
    settings = get_settings()
    ttl = settings.JWT_ACCESS_TTL_SECONDS
    now = datetime.now(UTC)
    payload: dict[str, Any] = {
        "sub": user.id,
        "org": user.org_id,
        "email": user.email,
        "role": user.role.value,
        "prole": user.platform_role.value,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=ttl)).timestamp()),
    }
    token = jwt.encode(payload, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)
    return token, ttl


def decode_access_token(token: str) -> AccessTokenClaims:
    """Decode and validate. Raises ``jwt.PyJWTError`` on anything suspect."""
    settings = get_settings()
    payload = jwt.decode(
        token,
        settings.JWT_SECRET,
        algorithms=[settings.JWT_ALGORITHM],
        options={"require": ["exp", "sub"]},
    )
    return AccessTokenClaims(
        user_id=payload["sub"],
        org_id=payload["org"],
        email=payload["email"],
        role=UserRole(payload["role"]),
        platform_role=PlatformRole(payload["prole"]),
        impersonation_id=payload.get("imp"),
        actor_id=payload.get("act"),
    )


async def issue_token_pair(
    session: AsyncSession,
    user: User,
    *,
    ip: str | None = None,
    user_agent: str | None = None,
    family_id: str | None = None,
) -> TokenPair:
    """Mint an access token and a fresh refresh token.

    ``family_id`` ties a rotated token to the login it descends from. A new login starts a
    new family.
    """
    access_token, ttl = create_access_token(user)

    # Opaque random string, not a JWT: refresh tokens need server-side revocation, which a
    # stateless signed token cannot provide.
    refresh = generate_refresh_token()
    settings = get_settings()

    session.add(
        RefreshToken(
            user_id=user.id,
            token_hash=sha256_hex(refresh),
            family_id=family_id or uuid.uuid4().hex,
            expires_at=datetime.now(UTC) + timedelta(seconds=settings.JWT_REFRESH_TTL_SECONDS),
            ip=ip,
            user_agent=user_agent,
        )
    )
    await session.flush()

    return TokenPair(access_token=access_token, refresh_token=refresh, expires_in=ttl)


class RefreshRejected(Exception):
    """The presented refresh token is unusable. Deliberately says no more than that."""


async def rotate_refresh_token(
    session: AsyncSession,
    token: str,
    *,
    ip: str | None = None,
    user_agent: str | None = None,
) -> tuple[TokenPair, User]:
    """Exchange a refresh token for a new pair.

    The presented token is revoked as part of issuing its replacement, so a stolen token is
    single-use and its reuse is detectable. The API client must therefore serialise refreshes
    — six parallel requests must not each try to refresh.
    """
    record = (
        await session.execute(
            sa.select(RefreshToken)
            .where(RefreshToken.token_hash == sha256_hex(token))
            .options(sa.orm.joinedload(RefreshToken.user))
        )
    ).scalar_one_or_none()

    if record is None:
        raise RefreshRejected("unknown or already-used refresh token")
    if record.revoked_at is not None:
        if await _is_benign_race(session, record):
            # Two tabs sharing the cookie refreshed at once. Hand the loser a token from the
            # same family so it stays signed in; the winner's token is unaffected.
            user = record.user
            if user is None or not user.is_active or user.is_suspended:
                raise RefreshRejected("account is inactive")
            pair = await issue_token_pair(
                session, user, ip=ip, user_agent=user_agent, family_id=record.family_id
            )
            return pair, user
        # A rotated token was presented again: either the legitimate client or a thief holds a
        # stale copy, and we cannot tell which. End every session descended from that login.
        # Committed here because the caller rolls back when it sees RefreshRejected.
        if record.family_id is not None:
            await revoke_family(session, record.family_id)
            await session.commit()
            log.warning("refresh token reuse: family revoked user=%s", record.user_id)
        raise RefreshRejected("unknown or already-used refresh token")

    expires_at = record.expires_at
    if expires_at.tzinfo is None:
        # SQLite round-trips datetimes without tzinfo; treat stored values as UTC.
        expires_at = expires_at.replace(tzinfo=UTC)
    if expires_at < datetime.now(UTC):
        raise RefreshRejected("expired refresh token")

    user = record.user
    if user is None or not user.is_active or user.is_suspended:
        raise RefreshRejected("account is inactive")

    record.revoked_at = datetime.now(UTC)
    await session.flush()

    pair = await issue_token_pair(
        session, user, ip=ip, user_agent=user_agent, family_id=record.family_id
    )
    return pair, user


#: Live tokens a family may hold from one rotation race: the winner and two replays.
_GRACE_MAX_LIVE = 3


async def _is_benign_race(session: AsyncSession, record: RefreshToken) -> bool:
    """True when ``record`` was rotated moments ago and its family still has a live token.

    The live-successor check separates rotation from an earlier family revocation, which leaves
    no unrevoked token behind. Logout revokes the whole family, so it never qualifies either.
    """
    grace = get_settings().REFRESH_REUSE_GRACE_SECONDS
    if grace <= 0 or record.family_id is None or record.revoked_at is None:
        return False
    revoked_at = record.revoked_at
    if revoked_at.tzinfo is None:
        revoked_at = revoked_at.replace(tzinfo=UTC)
    if datetime.now(UTC) - revoked_at > timedelta(seconds=grace):
        return False
    live = await session.scalar(
        sa.select(sa.func.count())
        .select_from(RefreshToken)
        .where(
            RefreshToken.family_id == record.family_id,
            RefreshToken.revoked_at.is_(None),
            RefreshToken.created_at >= revoked_at - timedelta(seconds=1),
        )
    )
    # At least the winner's token; at most the winner plus ``_GRACE_MAX_LIVE - 1`` replays, so a
    # client retrying in a loop cannot mint tokens without bound (the next one ends the family).
    return 1 <= int(live or 0) < _GRACE_MAX_LIVE


async def revoke_family(session: AsyncSession, family_id: str) -> int:
    result = await session.execute(
        sa.update(RefreshToken)
        .where(RefreshToken.family_id == family_id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=datetime.now(UTC))
        .execution_options(synchronize_session=False)
    )
    return int(getattr(result, "rowcount", 0) or 0)


async def revoke_refresh_token(session: AsyncSession, token: str) -> None:
    """Best-effort logout. Silent when the token is already gone.

    Revokes the whole family: tabs sharing a login share a family, and a sibling left live
    would let a replay of the logged-out token inside the grace window mint a new token.
    """
    family_id = await session.scalar(
        sa.select(RefreshToken.family_id).where(RefreshToken.token_hash == sha256_hex(token))
    )
    if family_id is not None:
        await revoke_family(session, family_id)
        return
    await session.execute(
        sa.update(RefreshToken)
        .where(
            RefreshToken.token_hash == sha256_hex(token),
            RefreshToken.revoked_at.is_(None),
        )
        .values(revoked_at=datetime.now(UTC))
    )
