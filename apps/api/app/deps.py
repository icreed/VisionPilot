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
from datetime import UTC, datetime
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
from .models import ImpersonationSession, User
from .security import decode_access_token
from .services import audit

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
    #: Staff user acting as this account, and the session that grants it. None for a normal login.
    impersonator_id: str | None = None
    impersonation_id: str | None = None
    impersonation_expires_at: datetime | None = None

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


#: What an impersonation session may never reach, even with GET: secrets, step-up and
#: enrolment, billing, exports and deletion, and the admin console itself.
IMPERSONATION_BLOCKED_PREFIXES = (
    "/api/auth/2fa",
    "/api/auth/ws-ticket",
    "/api/api-keys",
    "/api/webhook-endpoints",
    "/api/billing",
    "/api/compliance",
    "/api/push",
    "/api/admin",
    "/api/monitoring",
)
IMPERSONATION_END_PATH = "/api/auth/impersonation/end"
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _aware(value: datetime) -> datetime:
    # SQLite round-trips datetimes without tzinfo; stored values are UTC.
    return value if value.tzinfo else value.replace(tzinfo=UTC)


async def _check_impersonation(
    request: Request,
    session: AsyncSession,
    claims,
    user: User,  # noqa: ANN001
) -> ImpersonationSession:
    """Validate an impersonation token, enforce its limits, and audit the request.

    ``feature.impersonation`` is read from the database on every request (not the 30 second
    snapshot), so turning it off ends live sessions on every replica at once.
    """
    from .services.flags import EvalContext

    if not await request.app.state.flags.is_enabled_uncached(
        session, "feature.impersonation", EvalContext()
    ):
        raise _unauthorised("Impersonation session has ended")
    imp = await session.get(ImpersonationSession, claims.impersonation_id)
    now = datetime.now(UTC)
    if (
        imp is None
        or imp.subject_id != user.id
        or imp.actor_id != claims.actor_id
        or imp.ended_at is not None
        or _aware(imp.expires_at) <= now
    ):
        raise _unauthorised("Impersonation session has ended")
    actor = await session.get(User, imp.actor_id)
    if (
        actor is None
        or not actor.is_active
        or actor.is_suspended
        or actor.platform_role is not PlatformRole.PLATFORM_ADMIN
    ):
        raise _unauthorised("Impersonation session has ended")

    path = request.url.path
    method = request.method
    allowed_write = method == "POST" and path == IMPERSONATION_END_PATH
    blocked = (method not in _SAFE_METHODS and not allowed_write) or path.startswith(
        IMPERSONATION_BLOCKED_PREFIXES
    )
    await audit.record(
        session,
        action="impersonation.request",
        target_type="user",
        target_id=user.id,
        org_id=user.org_id,
        actor_id=imp.actor_id,
        ip=request.client.host if request.client else None,
        metadata={
            "sessionId": imp.id,
            "subjectId": user.id,
            "method": method,
            "path": path[:200],
            "blocked": blocked,
        },
    )
    await session.commit()
    if blocked:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "impersonation_restricted",
                "message": "Support sessions are read-only and cannot reach this resource.",
            },
        )
    return imp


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

    imp: ImpersonationSession | None = None
    if claims.impersonation_id is not None:
        imp = await _check_impersonation(request, session, claims, user)

    if imp is None and not request.url.path.startswith(_ENROLMENT_PATHS):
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
        impersonator_id=imp.actor_id if imp else None,
        impersonation_id=imp.id if imp else None,
        impersonation_expires_at=imp.expires_at if imp else None,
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


async def require_platform_staff(request: Request, user: CurrentUserDep) -> CurrentUser:
    """Any platform role may read the admin console. Only PLATFORM_ADMIN may change anything."""
    if user.platform_role is PlatformRole.NONE:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Platform staff access required"
        )
    if (
        user.platform_role is not PlatformRole.PLATFORM_ADMIN
        and request.method not in _SAFE_METHODS
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your platform role is read-only here",
        )
    return user


async def require_billing_staff(request: Request, user: CurrentUserDep) -> CurrentUser:
    """Billing admin pages: PLATFORM_ADMIN and BILLING may write, SUPPORT may read."""
    if user.platform_role in (PlatformRole.PLATFORM_ADMIN, PlatformRole.BILLING):
        return user
    if user.platform_role is PlatformRole.SUPPORT and request.method in _SAFE_METHODS:
        return user
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN, detail="Billing or platform access required"
    )


PlatformStaffDep = Annotated[CurrentUser, Depends(require_platform_staff)]
BillingStaffDep = Annotated[CurrentUser, Depends(require_billing_staff)]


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
