"""Account lifecycle helpers: single-use tokens, session revocation, verification gate."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from fastapi import HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession
from visionpilot_core.crypto import sha256_hex
from visionpilot_core.enums import ActionType, PlatformRole, TokenPurpose, UserRole

from ..models import OneTimeToken, RecoveryCode, RefreshToken, User
from ..schemas import UserOut
from .flags import EvalContext

#: Actions that send a message to a person. Creating or enabling one needs a verified address.
MESSAGE_ACTIONS = frozenset({ActionType.EMAIL, ActionType.SMS, ActionType.VOICE, ActionType.PUSH})

#: Password rules. bcrypt only reads 72 bytes, so longer input is refused rather than truncated.
PASSWORD_MIN_LENGTH = 12
PASSWORD_MAX_BYTES = 72


def password_problem(password: str) -> str | None:
    if len(password) < PASSWORD_MIN_LENGTH:
        return f"Password must be at least {PASSWORD_MIN_LENGTH} characters"
    if len(password.encode("utf-8")) > PASSWORD_MAX_BYTES:
        return f"Password must be at most {PASSWORD_MAX_BYTES} bytes"
    return None


async def create_token(
    session: AsyncSession,
    purpose: TokenPurpose,
    *,
    ttl_seconds: int,
    user_id: str | None = None,
    org_id: str | None = None,
    email: str | None = None,
    role: UserRole | None = None,
    created_by: str | None = None,
) -> tuple[str, OneTimeToken]:
    """Create a token. Returns the raw value (for the email) and the stored row (hash only)."""
    raw = secrets.token_urlsafe(32)
    row = OneTimeToken(
        purpose=purpose,
        token_hash=sha256_hex(raw),
        user_id=user_id,
        org_id=org_id,
        email=email,
        role=role,
        created_by=created_by,
        expires_at=datetime.now(UTC) + timedelta(seconds=ttl_seconds),
    )
    session.add(row)
    await session.flush()
    return raw, row


async def consume_token(
    session: AsyncSession, raw: str, purpose: TokenPurpose
) -> OneTimeToken | None:
    """Spend a token exactly once.

    One conditional UPDATE decides the winner, so two concurrent submissions cannot both
    succeed. Unknown, wrong purpose, expired and already used all return ``None`` alike.
    """
    token_hash = sha256_hex(raw)
    now = datetime.now(UTC)
    result = await session.execute(
        sa.update(OneTimeToken)
        .where(
            OneTimeToken.token_hash == token_hash,
            OneTimeToken.purpose == purpose,
            OneTimeToken.used_at.is_(None),
            OneTimeToken.expires_at > now,
        )
        .values(used_at=now)
    )
    if result.rowcount != 1:  # type: ignore[attr-defined]
        return None
    return (
        await session.execute(sa.select(OneTimeToken).where(OneTimeToken.token_hash == token_hash))
    ).scalar_one()


async def invalidate_tokens(session: AsyncSession, user_id: str, purpose: TokenPurpose) -> None:
    """Spend any still-open tokens of this purpose, so only the newest link works."""
    await session.execute(
        sa.update(OneTimeToken)
        .where(
            OneTimeToken.user_id == user_id,
            OneTimeToken.purpose == purpose,
            OneTimeToken.used_at.is_(None),
        )
        .values(used_at=datetime.now(UTC))
    )


async def revoke_all_sessions(session: AsyncSession, user_id: str) -> None:
    await session.execute(
        sa.update(RefreshToken)
        .where(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=datetime.now(UTC))
    )


def is_admin_role(role: UserRole, platform_role: PlatformRole) -> bool:
    return role in (UserRole.OWNER, UserRole.ADMIN) or platform_role is PlatformRole.PLATFORM_ADMIN


async def flag_on(request: Request, session: AsyncSession, key: str, ctx: EvalContext) -> bool:
    return bool(await request.app.state.flags.is_enabled(session, key, ctx))


async def two_factor_required(request: Request, session: AsyncSession, user: User) -> bool:
    """True when this user must enrol: an admin role, 2FA on, and not yet enrolled."""
    if user.totp_enabled_at is not None or not is_admin_role(user.role, user.platform_role):
        return False
    ctx = EvalContext(user_id=user.id, org_id=user.org_id)
    return await flag_on(request, session, "feature.two_factor", ctx)


async def user_out(request: Request, session: AsyncSession, user: User) -> UserOut:
    return UserOut(
        id=user.id,
        org_id=user.org_id,
        email=user.email,
        role=user.role,
        platform_role=user.platform_role,
        email_verified=user.email_verified_at is not None,
        two_factor_enabled=user.totp_enabled_at is not None,
        two_factor_required=await two_factor_required(request, session, user),
    )


async def require_verified_for_message_action(
    request: Request, session: AsyncSession, user_id: str, org_id: str, action_type: ActionType
) -> None:
    """Block message-sending actions for an unverified address while the flag is on."""
    if action_type not in MESSAGE_ACTIONS:
        return
    ctx = EvalContext(user_id=user_id, org_id=org_id)
    if not await flag_on(request, session, "feature.email_verification", ctx):
        return
    verified = (
        await session.execute(sa.select(User.email_verified_at).where(User.id == user_id))
    ).scalar_one_or_none()
    if verified is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "email_unverified",
                "message": "Verify your email address before adding actions that send messages.",
            },
        )


async def verify_second_factor(
    session: AsyncSession,
    user: User,
    *,
    totp_code: str | None,
    recovery_code: str | None,
) -> bool:
    """Check an authenticator code or spend a recovery code. Replays and reuse both fail.

    The accepted time step is written with a conditional UPDATE, so two parallel requests
    carrying the same code cannot both pass.
    """
    from visionpilot_core.crypto import SecretDecryptionError, decrypt_secret

    from ..config import get_settings
    from . import totp

    if totp_code and user.totp_secret_encrypted:
        try:
            secret = decrypt_secret(
                user.totp_secret_encrypted, get_settings().CREDENTIAL_ENCRYPTION_KEY
            )
        except SecretDecryptionError:
            return False
        step = totp.verify(secret, totp_code, last_step=user.totp_last_step)
        if step is None:
            return False
        result = await session.execute(
            sa.update(User)
            .where(
                User.id == user.id,
                sa.or_(User.totp_last_step.is_(None), User.totp_last_step < step),
            )
            .values(totp_last_step=step)
        )
        return result.rowcount == 1  # type: ignore[attr-defined]

    if recovery_code:
        result = await session.execute(
            sa.update(RecoveryCode)
            .where(
                RecoveryCode.user_id == user.id,
                RecoveryCode.code_hash == totp.hash_recovery_code(recovery_code),
                RecoveryCode.used_at.is_(None),
            )
            .values(used_at=datetime.now(UTC))
        )
        return result.rowcount == 1  # type: ignore[attr-defined]
    return False
