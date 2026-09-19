"""Authentication routes."""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, status

from ..deps import ClientIpDep, CurrentUserDep, SessionDep, UserAgentDep
from ..models import User
from ..schemas import (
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
from ..services import audit

log = logging.getLogger(__name__)

# No router-level auth dependency: these routes are how a caller *gets* authenticated.
router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/login", response_model=TokenResponse)
async def login(
    body: LoginRequest,
    session: SessionDep,
    ip: ClientIpDep,
    agent: UserAgentDep,
) -> TokenResponse:
    email = body.email.strip().lower()
    user = (await session.execute(sa.select(User).where(User.email == email))).scalar_one_or_none()

    # Always run the comparison, even for an unknown address: a short-circuit here leaks which
    # emails are registered via response timing.
    password_ok = verify_password(body.password, user.password_hash if user else None)

    if user is None or not password_ok or not user.is_active:
        # Deliberately indistinguishable between the three cases.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
        )

    user.last_login_at = datetime.now(UTC)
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
        user=UserOut(
            id=user.id,
            org_id=user.org_id,
            email=user.email,
            role=user.role,
            platform_role=user.platform_role,
        ),
    )


@router.post("/refresh", response_model=TokenResponse)
async def refresh(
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
        user=UserOut(
            id=user.id,
            org_id=user.org_id,
            email=user.email,
            role=user.role,
            platform_role=user.platform_role,
        ),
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
async def me(user: CurrentUserDep) -> UserOut:
    return UserOut(
        id=user.id,
        org_id=user.org_id,
        email=user.email,
        role=user.role,
        platform_role=user.platform_role,
    )
