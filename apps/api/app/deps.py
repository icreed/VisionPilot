"""Request dependencies: authentication, authorisation, and shared services.

These replace the NestJS global guards. FastAPI has no equivalent of a global guard with an
opt-out decorator, so the posture is inverted: every router that touches tenant data declares
``dependencies=[Depends(require_member)]`` at include time, and the handful of genuinely
public routes simply omit it. Enforcement is therefore visible in one place per router
instead of implied by a decorator on individual handlers.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Annotated

import jwt
import sqlalchemy as sa
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession
from visionpilot_core.enums import PlatformRole, UserRole

from .clientip import parse_networks, resolve_client_ip
from .config import get_settings
from .db import get_session
from .models import User
from .security import decode_access_token

log = logging.getLogger(__name__)

# auto_error=False so a missing header produces our own 401 with a consistent body rather
# than FastAPI's default shape.
_bearer = HTTPBearer(auto_error=False)

SessionDep = Annotated[AsyncSession, Depends(get_session)]


@dataclass(slots=True)
class CurrentUser:
    """Identity attached to an authenticated request."""

    id: str
    org_id: str
    email: str
    role: UserRole
    platform_role: PlatformRole

    @property
    def is_platform_admin(self) -> bool:
        return self.platform_role is PlatformRole.PLATFORM_ADMIN

    def can(self, required: UserRole) -> bool:
        return required.value in self.role.implied


def _unauthorised(detail: str = "Not authenticated") -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


#: Routes an admin without 2FA may still use, so they can enrol and sign out.
_ENROLMENT_PATHS = ("/api/auth/2fa", "/api/auth/me", "/api/auth/logout", "/api/flags")


async def get_current_user(
    request: Request,
    session: SessionDep,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)] = None,
) -> CurrentUser:
    """Resolve the caller from a bearer token.

    The user row is re-read on every request rather than trusting the token's claims. That
    costs one indexed primary-key lookup and buys immediate revocation: a deactivated account
    or a demoted role takes effect at once instead of lingering until the access token
    expires. For a product that can unlock doors, that tradeoff is not close.
    """
    if credentials is None or not credentials.credentials:
        raise _unauthorised()

    try:
        claims = decode_access_token(credentials.credentials)
    except jwt.ExpiredSignatureError:
        # Distinguished from a bad token so the client knows to refresh rather than re-login.
        raise _unauthorised("Access token expired") from None
    except jwt.PyJWTError:
        raise _unauthorised("Invalid access token") from None

    user = (
        await session.execute(sa.select(User).where(User.id == claims.user_id))
    ).scalar_one_or_none()

    if user is None or not user.is_active:
        raise _unauthorised("Account is inactive or no longer exists")
    if user.is_suspended:
        # Checked on every request, so a suspension takes effect immediately even for an
        # unexpired access token.
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account is suspended")

    if not request.url.path.startswith(_ENROLMENT_PATHS):
        from .services.accounts import two_factor_required

        if await two_factor_required(request, session, user):
            # Admin roles must enrol before doing anything else. Checked per request, so
            # turning the flag on takes effect for sessions that are already open.
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": "two_factor_enrolment_required",
                    "message": "Set up two-factor authentication to continue.",
                },
            )

    return CurrentUser(
        id=user.id,
        org_id=user.org_id,
        email=user.email,
        role=user.role,
        platform_role=user.platform_role,
    )


CurrentUserDep = Annotated[CurrentUser, Depends(get_current_user)]


def require_role(required: UserRole):
    """Dependency factory enforcing a minimum tenant role.

    Uses ``UserRole.implied`` so OWNER automatically satisfies an ADMIN requirement — writing
    the hierarchy out at each call site is how an owner eventually gets locked out of their
    own account.
    """

    async def _guard(user: CurrentUserDep) -> CurrentUser:
        if not user.can(required):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Requires {required.value} access",
            )
        return user

    return _guard


require_member = require_role(UserRole.MEMBER)
require_admin = require_role(UserRole.ADMIN)
require_owner = require_role(UserRole.OWNER)

AdminDep = Annotated[CurrentUser, Depends(require_admin)]


async def require_platform_admin(user: CurrentUserDep) -> CurrentUser:
    """Platform staff only.

    Separate from the tenant role ladder on purpose: a customer's ADMIN must never be able to
    reach model bindings, so this is not expressible as "a higher UserRole".
    """
    if not user.is_platform_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Platform administrator access required",
        )
    return user


PlatformAdminDep = Annotated[CurrentUser, Depends(require_platform_admin)]


def client_ip(request: Request) -> str | None:
    """Caller IP. X-Forwarded-For counts only when the peer is a configured trusted proxy.

    Used for audit records, never for authorisation.
    """
    peer = request.client.host if request.client else None
    trusted = parse_networks(get_settings().TRUSTED_PROXIES)
    return resolve_client_ip(peer, request.headers.get("x-forwarded-for"), trusted)


ClientIpDep = Annotated[str | None, Depends(client_ip)]


def user_agent(request: Request) -> str | None:
    value = request.headers.get("user-agent")
    return value[:400] if value else None


UserAgentDep = Annotated[str | None, Depends(user_agent)]


# ---------------------------------------------------------------- feature flags


def get_flags(request: Request):
    return request.app.state.flags


def require_flag(key: str):
    """Dependency that answers 404 while ``key`` is off, so a disabled feature does not reveal
    that it exists. Use as ``dependencies=[Depends(require_flag("feature.devices"))]``."""

    async def _guard(request: Request, session: SessionDep, user: CurrentUserDep) -> None:
        from .models import Organization
        from .services.flags import EvalContext

        plan = (
            await session.execute(
                sa.select(Organization.plan).where(Organization.id == user.org_id)
            )
        ).scalar_one_or_none()
        ctx = EvalContext(user_id=user.id, org_id=user.org_id, plan=plan)
        if not await request.app.state.flags.is_enabled(session, key, ctx):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")

    return _guard


def require_public_flag(key: str):
    """Like :func:`require_flag` for routes with no signed-in user (reset, invite accept).

    Evaluates the flag globally, so only the global value and the in-code default apply.
    """

    async def _guard(request: Request, session: SessionDep) -> None:
        from .services.flags import EvalContext

        if not await request.app.state.flags.is_enabled(session, key, EvalContext()):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")

    return _guard


# ---------------------------------------------------------------- shared services


async def get_redis(request: Request) -> AsyncIterator:
    """The app-wide Redis client, created once during startup."""
    bus = getattr(request.app.state, "bus", None)
    if bus is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Redis is not available",
        )
    yield bus


def get_storage(request: Request):
    storage = getattr(request.app.state, "storage", None)
    if storage is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Object storage is not configured",
        )
    return storage


def get_orchestrator(request: Request):
    orchestrator = getattr(request.app.state, "orchestrator", None)
    if orchestrator is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Action orchestrator is not available",
        )
    return orchestrator
