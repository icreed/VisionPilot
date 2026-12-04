"""Authentication routes."""

from __future__ import annotations

import hashlib
import logging
from datetime import UTC, datetime

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Request, status

from ..config import get_settings
from ..deps import ClientIpDep, CurrentUserDep, SessionDep, UserAgentDep
from ..models import User
from ..schemas import (
    ImpersonationInfo,
    LoginRequest,
    LogoutRequest,
    OkResponse,
    RefreshRequest,
    TokenResponse,
    UserOut,
)
from ..security import (
    RefreshRejected,
    issue_token_pair,
    revoke_refresh_token,
    rotate_refresh_token,
    verify_password,
)
from ..services import accounts, audit
from ..services.flags import EvalContext

log = logging.getLogger(__name__)

# No router-level auth dependency: these routes are how a caller *gets* authenticated.
router = APIRouter(prefix="/auth", tags=["auth"])


def _tiers(settings) -> list[tuple[int, float]]:  # noqa: ANN001
    """Progressive per account-and-IP throttle: (failures, window seconds) pairs."""
    n = settings.LOGIN_LOCKOUT_THRESHOLD
    base = settings.LOGIN_LOCKOUT_BASE_SECONDS
    return [
        (n, float(base)),
        (2 * n, float(min(base * 15, settings.LOGIN_LOCKOUT_MAX_SECONDS))),
        (3 * n, float(settings.LOGIN_LOCKOUT_MAX_SECONDS)),
    ]


def _throttled(seconds: int) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail="Too many failed attempts. Try again later.",
        headers={"Retry-After": str(max(seconds, 1))},
    )


@router.post("/login", response_model=TokenResponse)
async def login(
    request: Request,
    body: LoginRequest,
    session: SessionDep,
    ip: ClientIpDep,
    agent: UserAgentDep,
) -> TokenResponse:
    """Log in with throttling that a third party cannot turn into an account lockout.

    Failures are counted on three keys, all derived from the submitted email whether or not the
    account exists, so no answer reveals registration:

    - per client IP (any account): bounds credential stuffing from one source;
    - per account and IP: progressive waits for the client that keeps failing. Other IPs'
      failures do not touch this key, so an attacker cannot lock the owner out;
    - per account across IPs: past a threshold, a step-up (CAPTCHA) token is required when a
      verifier is configured. Without one, only clients that already failed are refused.
    """
    settings = get_settings()
    limiter = request.app.state.rate_limiter
    verifier = getattr(request.app.state, "step_up_verifier", None)
    email = body.email.strip().lower()
    email_key = hashlib.sha256(email.encode()).hexdigest()[:32]
    ip_key = f"login-fail-ip:{ip or 'unknown'}"
    pair_key = f"login-fail-pair:{email_key}:{ip or 'unknown'}"
    acct_key = f"login-fail-acct:{email_key}"
    window = float(settings.LOGIN_LOCKOUT_MAX_SECONDS)

    wait = await limiter.blocked_for(
        ip_key, [(settings.LOGIN_IP_FAIL_LIMIT, float(settings.LOGIN_IP_FAIL_WINDOW_SECONDS))]
    )
    wait = max(wait, await limiter.blocked_for(pair_key, _tiers(settings)))
    if wait:
        raise _throttled(wait)

    step_up_ok = False
    acct_failures = await limiter.count(acct_key, float(settings.LOGIN_IP_FAIL_WINDOW_SECONDS))
    if acct_failures >= settings.LOGIN_ACCOUNT_STEPUP_THRESHOLD:
        if verifier is not None:
            if not body.step_up_token or not await verifier.verify(body.step_up_token, ip):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={"code": "step_up_required", "message": "Verification required"},
                )
            step_up_ok = True
        elif await limiter.count(pair_key, float(settings.LOGIN_IP_FAIL_WINDOW_SECONDS)):
            raise _throttled(settings.LOGIN_LOCKOUT_BASE_SECONDS)

    user = (await session.execute(sa.select(User).where(User.email == email))).scalar_one_or_none()

    # Always run the comparison, even for an unknown address: a short-circuit here leaks which
    # emails are registered via response timing.
    password_ok = verify_password(body.password, user.password_hash if user else None)

    now = datetime.now(UTC)

    if user is None or not password_ok or not user.is_active or user.is_suspended:
        # Deliberately indistinguishable across every cause, including suspension, so the
        # response never confirms that an account exists.
        await limiter.record(ip_key, float(settings.LOGIN_IP_FAIL_WINDOW_SECONDS))
        await limiter.record(pair_key, window)
        await limiter.record(acct_key, float(settings.LOGIN_IP_FAIL_WINDOW_SECONDS))
        if user is not None:
            user.failed_login_count += 1
            if user.failed_login_count % settings.LOGIN_LOCKOUT_THRESHOLD == 0:
                await audit.record(
                    session,
                    action="auth.throttled",
                    target_type="user",
                    target_id=user.id,
                    org_id=user.org_id,
                    ip=ip,
                    user_agent=agent,
                    metadata={"failures": user.failed_login_count, "stepUp": step_up_ok},
                )
            await session.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
        )

    if user.totp_enabled_at is not None and await accounts.flag_on(
        request, session, "feature.two_factor", EvalContext(user_id=user.id, org_id=user.org_id)
    ):
        if not body.totp_code and not body.recovery_code:
            # The password was right, so asking for the second factor reveals nothing new.
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={"code": "two_factor_required", "message": "Enter your verification code"},
            )
        if not await accounts.verify_second_factor(
            session, user, totp_code=body.totp_code, recovery_code=body.recovery_code
        ):
            await limiter.record(ip_key, float(settings.LOGIN_IP_FAIL_WINDOW_SECONDS))
            await limiter.record(pair_key, window)
            await limiter.record(acct_key, float(settings.LOGIN_IP_FAIL_WINDOW_SECONDS))
            user.failed_login_count += 1
            await audit.record(
                session,
                action="auth.two_factor_failed",
                target_type="user",
                target_id=user.id,
                org_id=user.org_id,
                ip=ip,
                user_agent=agent,
            )
            await session.commit()
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={"code": "two_factor_invalid", "message": "Invalid verification code"},
            )
        if body.recovery_code and not body.totp_code:
            await audit.record(
                session,
                action="auth.recovery_code_used",
                target_type="user",
                target_id=user.id,
                org_id=user.org_id,
                actor_id=user.id,
                ip=ip,
                user_agent=agent,
            )

    user.failed_login_count = 0
    user.locked_until = None
    user.last_login_at = now
    pair = await issue_token_pair(session, user, ip=ip, user_agent=agent)

    await audit.record(
        session,
        action="auth.login",
        target_type="user",
        target_id=user.id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
        user_agent=agent,
    )
    await session.commit()

    return TokenResponse(
        access_token=pair.access_token,
        refresh_token=pair.refresh_token,
        expires_in=pair.expires_in,
        user=await accounts.user_out(request, session, user),
    )


@router.post("/refresh", response_model=TokenResponse)
async def refresh(
    request: Request,
    body: RefreshRequest,
    session: SessionDep,
    ip: ClientIpDep,
    agent: UserAgentDep,
) -> TokenResponse:
    """Exchange a refresh token for a new pair.

    Tokens rotate on every use, so clients must serialise refreshes — several in flight at once
    means all but one present an already-revoked token.
    """
    try:
        pair, user = await rotate_refresh_token(
            session, body.refresh_token, ip=ip, user_agent=agent
        )
    except RefreshRejected:
        # One message for every failure mode; a client cannot probe token validity.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Refresh token is invalid or expired",
        ) from None

    await session.commit()
    return TokenResponse(
        access_token=pair.access_token,
        refresh_token=pair.refresh_token,
        expires_in=pair.expires_in,
        user=await accounts.user_out(request, session, user),
    )


@router.post("/logout", response_model=OkResponse)
async def logout(body: LogoutRequest, session: SessionDep) -> OkResponse:
    """Revoke a refresh token.

    Unauthenticated on purpose: a client whose access token has already expired must still be
    able to invalidate its refresh token server-side.
    """
    await revoke_refresh_token(session, body.refresh_token)
    await session.commit()
    return OkResponse()


@router.get("/me", response_model=UserOut)
async def me(request: Request, session: SessionDep, user: CurrentUserDep) -> UserOut:
    row = (await session.execute(sa.select(User).where(User.id == user.id))).scalar_one()
    out = await accounts.user_out(request, session, row)
    if user.impersonation_id and user.impersonator_id and user.impersonation_expires_at:
        out.impersonation = ImpersonationInfo(
            session_id=user.impersonation_id,
            actor_id=user.impersonator_id,
            expires_at=user.impersonation_expires_at,
        )
    return out
