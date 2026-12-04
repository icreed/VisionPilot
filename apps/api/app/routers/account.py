"""Account lifecycle: invite accept, password reset, email verification, two-factor, WS tickets.

Public routes (no bearer) sit behind ``require_public_flag`` and are throttled per client IP by
``RateLimitMiddleware`` plus per target address here. Links in email use the URL fragment
(``#token=``) so the token reaches neither server logs nor a Referer header.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated

import jwt
import sqlalchemy as sa
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from pydantic import Field
from sqlalchemy.ext.asyncio import AsyncSession
from visionpilot_core.crypto import encrypt_secret
from visionpilot_core.enums import PlatformRole, TokenPurpose
from visionpilot_core.schema import CamelModel

from ..config import get_settings
from ..deps import (
    ClientIpDep,
    CurrentUserDep,
    SessionDep,
    UserAgentDep,
    require_flag,
    require_public_flag,
)
from ..models import Organization, RecoveryCode, User
from ..schemas import OkResponse
from ..security import hash_password, verify_password
from ..services import accounts, audit, totp
from ..services.breached import breached_problem
from ..services.email import OutboundEmail, send_safely

log = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["account"])

WS_AUDIENCE = "vp-ws"

#: Mails per target address per window. Beyond it the request still answers normally but no
#: mail is sent, so the limit cannot be used to probe or to flood a mailbox.
MAIL_PER_ADDRESS = 3
MAIL_WINDOW_SECONDS = 3600.0


class InviteAcceptRequest(CamelModel):
    token: Annotated[str, Field(min_length=20, max_length=200)]
    password: Annotated[str, Field(max_length=256)]
    name: Annotated[str | None, Field(max_length=200)] = None


class ResetRequest(CamelModel):
    email: Annotated[str, Field(max_length=320)]


class ResetConfirm(CamelModel):
    token: Annotated[str, Field(min_length=20, max_length=200)]
    password: Annotated[str, Field(max_length=256)]


class TokenOnly(CamelModel):
    token: Annotated[str, Field(min_length=20, max_length=200)]


class EnrolOut(CamelModel):
    secret: str
    otpauth_uri: str


class CodeBody(CamelModel):
    code: Annotated[str, Field(min_length=6, max_length=16)]


class DisableBody(CamelModel):
    password: Annotated[str, Field(max_length=256)]
    code: Annotated[str | None, Field(max_length=16)] = None
    recovery_code: Annotated[str | None, Field(max_length=40)] = None


class RecoveryCodesOut(CamelModel):
    recovery_codes: list[str]


class WsTicketOut(CamelModel):
    ticket: str
    expires_in: int


def _bad(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)


def _link(path: str, token: str) -> str:
    return f"{get_settings().WEB_BASE_URL.rstrip('/')}{path}#token={token}"


async def _mail_allowed(request: Request, address: str) -> bool:
    key = "acct-mail:" + hashlib.sha256(address.lower().encode()).hexdigest()[:32]
    decision = await request.app.state.rate_limiter.check(
        key, MAIL_PER_ADDRESS, MAIL_WINDOW_SECONDS, fail_closed=True
    )
    return decision.allowed


#: Failed second-factor attempts per user: a few quick ones wait, many in an hour wait longer.
TWO_FA_FAIL_TIERS = [(5, 300.0), (10, 3600.0)]
TWO_FA_FAIL_TTL = 3600.0


async def _two_factor_gate(request: Request, user_id: str) -> None:
    wait = await request.app.state.rate_limiter.blocked_for(
        f"2fa-fail:{user_id}", TWO_FA_FAIL_TIERS
    )
    if wait:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many incorrect codes. Try again later.",
            headers={"Retry-After": str(wait)},
        )


async def _two_factor_failed(request: Request, user_id: str) -> None:
    await request.app.state.rate_limiter.record(f"2fa-fail:{user_id}", TWO_FA_FAIL_TTL)


def _sender(request: Request):  # noqa: ANN202
    return request.app.state.email_sender


# ---------------------------------------------------------------- invite accept


@router.post(
    "/invites/accept",
    response_model=OkResponse,
    dependencies=[Depends(require_public_flag("feature.invites"))],
)
async def accept_invite(
    body: InviteAcceptRequest,
    request: Request,
    session: SessionDep,
    ip: ClientIpDep,
    agent: UserAgentDep,
) -> OkResponse:
    problem = accounts.password_problem(body.password) or await breached_problem(
        request, session, body.password
    )
    if problem:
        # Checked before the token is spent, so a weak password does not burn the invite.
        raise _bad(problem)

    invite = await accounts.consume_token(session, body.token, TokenPurpose.INVITE)
    generic = _bad("This invite is invalid or has expired")
    if invite is None or not invite.email or not invite.org_id or invite.role is None:
        raise generic
    org = await session.get(Organization, invite.org_id)
    taken = (
        await session.execute(sa.select(User.id).where(User.email == invite.email))
    ).scalar_one_or_none()
    if org is None or taken is not None:
        await session.rollback()
        raise generic

    user = User(
        org_id=invite.org_id,
        email=invite.email,
        password_hash=hash_password(body.password),
        name=body.name,
        role=invite.role,
        platform_role=PlatformRole.NONE,
        # Receiving the invite at this address proves control of it.
        email_verified_at=datetime.now(UTC),
    )
    session.add(user)
    await session.flush()
    await audit.record(
        session,
        action="invite.accepted",
        target_type="user",
        target_id=user.id,
        org_id=user.org_id,
        actor_id=user.id,
        metadata={"inviteId": invite.id, "role": invite.role.value},
        ip=ip,
        user_agent=agent,
    )
    await session.commit()
    return OkResponse()


# ---------------------------------------------------------------- password reset


@router.post(
    "/password-reset/request",
    response_model=OkResponse,
    dependencies=[Depends(require_public_flag("feature.password_reset"))],
)
async def request_password_reset(
    body: ResetRequest,
    request: Request,
    session: SessionDep,
    ip: ClientIpDep,
    background: BackgroundTasks,
) -> OkResponse:
    """Always answers the same, whether or not the address is registered."""
    email = body.email.strip().lower()
    user = (await session.execute(sa.select(User).where(User.email == email))).scalar_one_or_none()
    if user is not None and user.is_active and not user.is_suspended:
        if await _mail_allowed(request, email):
            await accounts.invalidate_tokens(session, user.id, TokenPurpose.PASSWORD_RESET)
            raw, _ = await accounts.create_token(
                session,
                TokenPurpose.PASSWORD_RESET,
                ttl_seconds=get_settings().PASSWORD_RESET_TTL_SECONDS,
                user_id=user.id,
            )
            await audit.record(
                session,
                action="password_reset.requested",
                target_type="user",
                target_id=user.id,
                org_id=user.org_id,
                ip=ip,
            )
            await session.commit()
            # After the response, so a known address costs the caller no extra SMTP latency.
            background.add_task(
                send_safely,
                _sender(request),
                OutboundEmail(
                    to=user.email,
                    subject="Reset your VisionPilot password",
                    text=(
                        "Use this link within 30 minutes to choose a new password:\n\n"
                        f"{_link('/reset-password', raw)}\n\n"
                        "If you did not ask for this, ignore this email."
                    ),
                ),
            )
    return OkResponse()


@router.post(
    "/password-reset/confirm",
    response_model=OkResponse,
    dependencies=[Depends(require_public_flag("feature.password_reset"))],
)
async def confirm_password_reset(
    body: ResetConfirm,
    request: Request,
    session: SessionDep,
    ip: ClientIpDep,
    agent: UserAgentDep,
) -> OkResponse:
    problem = accounts.password_problem(body.password) or await breached_problem(
        request, session, body.password
    )
    if problem:
        raise _bad(problem)
    row = await accounts.consume_token(session, body.token, TokenPurpose.PASSWORD_RESET)
    user = await session.get(User, row.user_id) if row and row.user_id else None
    if user is None or not user.is_active:
        await session.rollback()
        raise _bad("This reset link is invalid or has expired")

    user.password_hash = hash_password(body.password)
    user.failed_login_count = 0
    user.locked_until = None
    if user.email_verified_at is None:
        # The link went to this mailbox, so the address is proven.
        user.email_verified_at = datetime.now(UTC)
    await accounts.revoke_all_sessions(session, user.id)
    await accounts.invalidate_tokens(session, user.id, TokenPurpose.PASSWORD_RESET)
    await audit.record(
        session,
        action="password_reset.completed",
        target_type="user",
        target_id=user.id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
        user_agent=agent,
    )
    await session.commit()
    return OkResponse()


# ---------------------------------------------------------------- email verification


@router.post(
    "/email-verification/send",
    response_model=OkResponse,
    dependencies=[Depends(require_flag("feature.email_verification"))],
)
async def send_verification(
    request: Request, session: SessionDep, user: CurrentUserDep, ip: ClientIpDep
) -> OkResponse:
    row = (await session.execute(sa.select(User).where(User.id == user.id))).scalar_one()
    if row.email_verified_at is not None:
        return OkResponse()
    if not await _mail_allowed(request, row.email):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many verification emails. Try again later.",
            headers={"Retry-After": str(int(MAIL_WINDOW_SECONDS))},
        )
    await accounts.invalidate_tokens(session, row.id, TokenPurpose.EMAIL_VERIFY)
    raw, _ = await accounts.create_token(
        session,
        TokenPurpose.EMAIL_VERIFY,
        ttl_seconds=get_settings().EMAIL_VERIFY_TTL_SECONDS,
        user_id=row.id,
    )
    await audit.record(
        session,
        action="email_verification.sent",
        target_type="user",
        target_id=row.id,
        org_id=row.org_id,
        actor_id=row.id,
        ip=ip,
    )
    await session.commit()
    await send_safely(
        _sender(request),
        OutboundEmail(
            to=row.email,
            subject="Verify your VisionPilot email address",
            text=f"Confirm this address within 24 hours:\n\n{_link('/verify-email', raw)}\n",
        ),
    )
    return OkResponse()


@router.post(
    "/email-verification/confirm",
    response_model=OkResponse,
    dependencies=[Depends(require_public_flag("feature.email_verification"))],
)
async def confirm_verification(body: TokenOnly, session: SessionDep, ip: ClientIpDep) -> OkResponse:
    row = await accounts.consume_token(session, body.token, TokenPurpose.EMAIL_VERIFY)
    user = await session.get(User, row.user_id) if row and row.user_id else None
    if user is None:
        await session.rollback()
        raise _bad("This verification link is invalid or has expired")
    if user.email_verified_at is None:
        user.email_verified_at = datetime.now(UTC)
    await audit.record(
        session,
        action="email_verification.confirmed",
        target_type="user",
        target_id=user.id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
    )
    await session.commit()
    return OkResponse()


# ---------------------------------------------------------------- two-factor

_TWO_FA = [Depends(require_flag("feature.two_factor"))]


async def _load(session: AsyncSession, user_id: str) -> User:
    return (await session.execute(sa.select(User).where(User.id == user_id))).scalar_one()


async def _new_recovery_codes(session: AsyncSession, user_id: str) -> list[str]:
    await session.execute(sa.delete(RecoveryCode).where(RecoveryCode.user_id == user_id))
    codes = totp.generate_recovery_codes()
    session.add_all(
        [RecoveryCode(user_id=user_id, code_hash=totp.hash_recovery_code(c)) for c in codes]
    )
    return codes


@router.post("/2fa/enrol", response_model=EnrolOut, dependencies=_TWO_FA)
async def enrol_two_factor(session: SessionDep, user: CurrentUserDep, ip: ClientIpDep) -> EnrolOut:
    """Start enrolment. Two-factor stays off until a code from the app is confirmed."""
    row = await _load(session, user.id)
    if row.totp_enabled_at is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Already enrolled")
    settings = get_settings()
    secret = totp.generate_secret()
    row.totp_secret_encrypted = encrypt_secret(secret, settings.CREDENTIAL_ENCRYPTION_KEY)
    row.totp_last_step = None
    await audit.record(
        session,
        action="two_factor.enrol_started",
        target_type="user",
        target_id=row.id,
        org_id=row.org_id,
        actor_id=row.id,
        ip=ip,
    )
    await session.commit()
    return EnrolOut(
        secret=secret,
        otpauth_uri=totp.otpauth_uri(secret, row.email, settings.TOTP_ISSUER),
    )


@router.post("/2fa/confirm", response_model=RecoveryCodesOut, dependencies=_TWO_FA)
async def confirm_two_factor(
    body: CodeBody, request: Request, session: SessionDep, user: CurrentUserDep, ip: ClientIpDep
) -> RecoveryCodesOut:
    row = await _load(session, user.id)
    if row.totp_enabled_at is not None or not row.totp_secret_encrypted:
        raise _bad("Start enrolment first")
    await _two_factor_gate(request, user.id)
    if not await accounts.verify_second_factor(
        session, row, totp_code=body.code, recovery_code=None
    ):
        await _two_factor_failed(request, user.id)
        raise _bad("That code is not valid")
    row.totp_enabled_at = datetime.now(UTC)
    codes = await _new_recovery_codes(session, row.id)
    await audit.record(
        session,
        action="two_factor.enabled",
        target_type="user",
        target_id=row.id,
        org_id=row.org_id,
        actor_id=row.id,
        ip=ip,
    )
    await session.commit()
    return RecoveryCodesOut(recovery_codes=codes)


@router.post("/2fa/recovery-codes", response_model=RecoveryCodesOut, dependencies=_TWO_FA)
async def regenerate_recovery_codes(
    body: CodeBody, request: Request, session: SessionDep, user: CurrentUserDep, ip: ClientIpDep
) -> RecoveryCodesOut:
    """Replace all recovery codes. Needs a current authenticator code."""
    row = await _load(session, user.id)
    if row.totp_enabled_at is None:
        raise _bad("Two-factor is not enabled")
    await _two_factor_gate(request, user.id)
    if not await accounts.verify_second_factor(
        session, row, totp_code=body.code, recovery_code=None
    ):
        await _two_factor_failed(request, user.id)
        raise _bad("That code is not valid")
    codes = await _new_recovery_codes(session, row.id)
    await audit.record(
        session,
        action="two_factor.recovery_regenerated",
        target_type="user",
        target_id=row.id,
        org_id=row.org_id,
        actor_id=row.id,
        ip=ip,
    )
    await session.commit()
    return RecoveryCodesOut(recovery_codes=codes)


@router.post("/2fa/disable", response_model=OkResponse, dependencies=_TWO_FA)
async def disable_two_factor(
    body: DisableBody, request: Request, session: SessionDep, user: CurrentUserDep, ip: ClientIpDep
) -> OkResponse:
    row = await _load(session, user.id)
    if accounts.is_admin_role(row.role, row.platform_role):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin roles must keep two-factor enabled",
        )
    if row.totp_enabled_at is None:
        return OkResponse()
    await _two_factor_gate(request, user.id)
    if not verify_password(body.password, row.password_hash) or not (
        await accounts.verify_second_factor(
            session, row, totp_code=body.code, recovery_code=body.recovery_code
        )
    ):
        await _two_factor_failed(request, user.id)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Verification failed")
    row.totp_enabled_at = None
    row.totp_secret_encrypted = None
    row.totp_last_step = None
    await session.execute(sa.delete(RecoveryCode).where(RecoveryCode.user_id == row.id))
    await accounts.revoke_all_sessions(session, row.id)
    await audit.record(
        session,
        action="two_factor.disabled",
        target_type="user",
        target_id=row.id,
        org_id=row.org_id,
        actor_id=row.id,
        ip=ip,
    )
    await session.commit()
    return OkResponse()


# ---------------------------------------------------------------- websocket ticket


def make_ws_ticket(user: CurrentUserDep) -> tuple[str, int]:
    settings = get_settings()
    ttl = settings.WS_TICKET_TTL_SECONDS
    now = datetime.now(UTC)
    payload = {
        "sub": user.id,
        "org": user.org_id,
        "aud": WS_AUDIENCE,
        "jti": secrets.token_urlsafe(16),
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=ttl)).timestamp()),
    }
    return jwt.encode(payload, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM), ttl


def decode_ws_ticket(ticket: str) -> dict:
    settings = get_settings()
    return jwt.decode(
        ticket,
        settings.JWT_SECRET,
        algorithms=[settings.JWT_ALGORITHM],
        audience=WS_AUDIENCE,
        options={"require": ["exp", "sub", "org", "jti"]},
    )


@router.post(
    "/ws-ticket",
    response_model=WsTicketOut,
    dependencies=[Depends(require_flag("feature.cookie_sessions"))],
)
async def ws_ticket(user: CurrentUserDep) -> WsTicketOut:
    """A 30 second, single-use ticket for the Socket.IO handshake.

    Lets the browser keep its access token out of the socket URL and auth payload. The ticket
    carries ``aud=vp-ws`` so it cannot be replayed as a bearer token, and the socket accepts it
    once (tracked in the rate limiter backend, so it holds across replicas).
    """
    ticket, ttl = make_ws_ticket(user)
    return WsTicketOut(ticket=ticket, expires_in=ttl)
