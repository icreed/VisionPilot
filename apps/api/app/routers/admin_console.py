"""Platform admin console: feature flags, user management, per-feature activity.

Every route requires platform-admin, declared once at router level. Every write records an
audit row with the actor, the old and new value and the reason. Activity data is metadata only.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import Field
from visionpilot_core.enums import PlatformRole, UserRole
from visionpilot_core.schema import CamelModel

from ..db import rowcount
from ..deps import (
    ClientIpDep,
    PlatformAdminDep,
    PlatformStaffDep,
    SessionDep,
    UserAgentDep,
    require_platform_staff,
)
from ..models import AuditLog, FeatureFlag, FeatureFlagRule, Organization, RefreshToken, User
from ..pagination import Page, paginate
from ..schemas import OkResponse
from ..services import audit
from ..services.flags import DEFAULT_FLAGS, EvalContext, ensure_defaults

log = logging.getLogger(__name__)

router = APIRouter(
    prefix="/admin",
    tags=["admin"],
    dependencies=[Depends(require_platform_staff)],
)

DEFAULT_KEYS = {d.key for d in DEFAULT_FLAGS}
FLAG_KEY = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z0-9_]+)+$")
LimitQ = Annotated[int | None, Query(description="Page size, default 50, max 200")]
CursorQ = Annotated[str | None, Query()]


def _like(term: str) -> str:
    """Escape LIKE wildcards in user input so a search for ``%`` matches a literal percent."""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# ============================================================ feature flags


class FlagOut(CamelModel):
    key: str
    kind: str
    description: str
    enabled: bool
    critical: bool
    rollout_percent: int
    override_count: int
    updated_by: str | None
    updated_at: datetime


class RuleOut(CamelModel):
    id: str
    scope: str
    scope_ref: str
    enabled: bool
    rollout_percent: int
    reason: str | None
    updated_by: str | None
    updated_at: datetime


class HistoryOut(CamelModel):
    id: str
    created_at: datetime
    action: str
    actor_id: str | None
    metadata: dict


class FlagDetailOut(FlagOut):
    rules: list[RuleOut]
    history: list[HistoryOut]


class FlagCreate(CamelModel):
    key: Annotated[str, Field(min_length=3, max_length=120)]
    kind: Literal["feature", "ui_component", "kill_switch", "experiment"] = "feature"
    description: Annotated[str, Field(max_length=500)] = ""
    enabled: bool = False
    critical: bool = False
    rollout_percent: Annotated[int, Field(ge=0, le=100)] = 100
    reason: Annotated[str, Field(min_length=1, max_length=500)]


class FlagUpdate(CamelModel):
    description: Annotated[str, Field(max_length=500)] | None = None
    enabled: bool | None = None
    critical: bool | None = None
    rollout_percent: Annotated[int, Field(ge=0, le=100)] | None = None
    reason: Annotated[str, Field(min_length=1, max_length=500)]
    #: Required when toggling a kill switch or a critical flag.
    confirm: bool = False


class RuleCreate(CamelModel):
    scope: Literal["user", "org", "plan"]
    scope_ref: Annotated[str, Field(min_length=1, max_length=64)]
    enabled: bool
    rollout_percent: Annotated[int, Field(ge=0, le=100)] = 100
    reason: Annotated[str, Field(min_length=1, max_length=500)]
    confirm: bool = False


class PreviewOut(CamelModel):
    key: str
    user_id: str
    enabled: bool


def _flag_out(flag: FeatureFlag, overrides: int) -> FlagOut:
    return FlagOut(
        key=flag.key,
        kind=flag.kind,
        description=flag.description,
        enabled=flag.enabled,
        critical=flag.critical,
        rollout_percent=flag.rollout_percent,
        override_count=overrides,
        updated_by=flag.updated_by,
        updated_at=flag.updated_at,
    )


def _needs_confirmation(flag: FeatureFlag) -> bool:
    return flag.kind == "kill_switch" or flag.critical or flag.key.startswith("kill.")


def _require_confirm(flag: FeatureFlag, confirm: bool) -> None:
    if _needs_confirmation(flag) and not confirm:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This flag is critical. Resend with confirm=true to proceed.",
        )


async def _get_flag(session: SessionDep, key: str) -> FeatureFlag:
    flag = await session.get(FeatureFlag, key)
    if flag is None and key in DEFAULT_KEYS:
        # A code-defined flag nobody has touched yet has no row. Materialise the defaults.
        await ensure_defaults(session)
        flag = await session.get(FeatureFlag, key)
    if flag is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Flag not found")
    return flag


def _notify_kill_change(flag: FeatureFlag, actor_id: str, enabled: bool) -> None:
    # No admin channel exists yet; a warning log is the alertable stand-in.
    if flag.key.startswith("kill.") or flag.kind == "kill_switch":
        log.warning("KILL SWITCH CHANGED key=%s enabled=%s actor=%s", flag.key, enabled, actor_id)


@router.get("/flags", response_model=Page[FlagOut])
async def list_flags(
    session: SessionDep,
    _: PlatformStaffDep,
    q: Annotated[str | None, Query(max_length=100)] = None,
    prefix: Annotated[str | None, Query(max_length=40)] = None,
    limit: LimitQ = None,
    cursor: CursorQ = None,
) -> Page[FlagOut]:
    if await ensure_defaults(session):
        await session.commit()

    overrides = (
        sa.select(sa.func.count(FeatureFlagRule.id))
        .where(FeatureFlagRule.flag_key == FeatureFlag.key)
        .correlate(FeatureFlag)
        .scalar_subquery()
    )
    query = sa.select(FeatureFlag, overrides)
    if q:
        query = query.where(FeatureFlag.key.ilike(f"%{_like(q)}%", escape="\\"))
    if prefix:
        query = query.where(FeatureFlag.key.like(f"{_like(prefix)}%", escape="\\"))

    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=FeatureFlag.created_at,
        id_col=FeatureFlag.key,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].key),
        descending=False,
        filters={"q": q, "prefix": prefix},
    )
    return Page[FlagOut](items=[_flag_out(r[0], r[1]) for r in rows], next_cursor=next_cursor)


@router.post("/flags", response_model=FlagOut, status_code=status.HTTP_201_CREATED)
async def create_flag(
    body: FlagCreate,
    request: Request,
    session: SessionDep,
    user: PlatformAdminDep,
    ip: ClientIpDep,
    agent: UserAgentDep,
) -> FlagOut:
    if not FLAG_KEY.match(body.key):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Flag key must look like 'feature.name' (lowercase, dots, underscores)",
        )
    if await session.get(FeatureFlag, body.key) is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Flag already exists")

    flag = FeatureFlag(
        key=body.key,
        kind=body.kind,
        description=body.description,
        enabled=body.enabled,
        critical=body.critical,
        rollout_percent=body.rollout_percent,
        updated_by=user.id,
    )
    session.add(flag)
    await session.flush()
    await audit.record(
        session,
        action="flag.created",
        target_type="flag",
        target_id=flag.key,
        actor_id=user.id,
        ip=ip,
        user_agent=agent,
        metadata={
            "scope": "global",
            "old": None,
            "new": {"enabled": body.enabled, "rolloutPercent": body.rollout_percent},
            "reason": body.reason,
        },
    )
    await session.commit()
    request.app.state.flags.invalidate()
    return _flag_out(flag, 0)


@router.get("/flags/{key}", response_model=FlagDetailOut)
async def get_flag(key: str, session: SessionDep, _: PlatformStaffDep) -> FlagDetailOut:
    flag = await _get_flag(session, key)
    rules = (
        (
            await session.execute(
                sa.select(FeatureFlagRule)
                .where(FeatureFlagRule.flag_key == key)
                .order_by(FeatureFlagRule.created_at, FeatureFlagRule.id)
            )
        )
        .scalars()
        .all()
    )
    history = (
        (
            await session.execute(
                sa.select(AuditLog)
                .where(AuditLog.target_type == "flag", AuditLog.target_id == key)
                .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
                .limit(50)
            )
        )
        .scalars()
        .all()
    )
    base = _flag_out(flag, len(rules))
    return FlagDetailOut(
        **base.model_dump(by_alias=False),
        rules=[
            RuleOut(
                id=r.id,
                scope=r.scope,
                scope_ref=r.scope_ref,
                enabled=r.enabled,
                rollout_percent=r.rollout_percent,
                reason=r.reason,
                updated_by=r.updated_by,
                updated_at=r.updated_at,
            )
            for r in rules
        ],
        history=[
            HistoryOut(
                id=h.id,
                created_at=h.created_at,
                action=h.action,
                actor_id=h.actor_id,
                metadata=dict(h.metadata_json or {}),
            )
            for h in history
        ],
    )


@router.patch("/flags/{key}", response_model=FlagOut)
async def update_flag(
    key: str,
    body: FlagUpdate,
    request: Request,
    session: SessionDep,
    user: PlatformAdminDep,
    ip: ClientIpDep,
    agent: UserAgentDep,
) -> FlagOut:
    flag = await _get_flag(session, key)
    changed = body.model_fields_set - {"reason", "confirm"}
    if not changed:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Nothing to change")
    if "enabled" in changed or "rollout_percent" in changed:
        _require_confirm(flag, body.confirm)

    old = {
        "enabled": flag.enabled,
        "rolloutPercent": flag.rollout_percent,
        "critical": flag.critical,
    }
    if body.description is not None:
        flag.description = body.description
    if body.enabled is not None:
        flag.enabled = body.enabled
    if body.critical is not None:
        flag.critical = body.critical
    if body.rollout_percent is not None:
        flag.rollout_percent = body.rollout_percent
    flag.updated_by = user.id

    await audit.record(
        session,
        action="flag.updated",
        target_type="flag",
        target_id=key,
        actor_id=user.id,
        ip=ip,
        user_agent=agent,
        metadata={
            "scope": "global",
            "old": old,
            "new": {
                "enabled": flag.enabled,
                "rolloutPercent": flag.rollout_percent,
                "critical": flag.critical,
            },
            "reason": body.reason,
        },
    )
    await session.commit()
    request.app.state.flags.invalidate()
    _notify_kill_change(flag, user.id, flag.enabled)

    count = (
        await session.execute(
            sa.select(sa.func.count(FeatureFlagRule.id)).where(FeatureFlagRule.flag_key == key)
        )
    ).scalar_one()
    return _flag_out(flag, count)


@router.delete("/flags/{key}", response_model=OkResponse)
async def delete_flag(
    key: str,
    request: Request,
    session: SessionDep,
    user: PlatformAdminDep,
    ip: ClientIpDep,
    agent: UserAgentDep,
    reason: Annotated[str, Query(min_length=1, max_length=500)],
) -> OkResponse:
    flag = await _get_flag(session, key)
    await session.delete(flag)
    await audit.record(
        session,
        action="flag.deleted",
        target_type="flag",
        target_id=key,
        actor_id=user.id,
        ip=ip,
        user_agent=agent,
        metadata={
            "scope": "global",
            "old": {"enabled": flag.enabled},
            "new": None,
            "reason": reason,
        },
    )
    await session.commit()
    request.app.state.flags.invalidate()
    return OkResponse()


@router.post("/flags/{key}/rules", response_model=RuleOut, status_code=status.HTTP_201_CREATED)
async def upsert_rule(
    key: str,
    body: RuleCreate,
    request: Request,
    session: SessionDep,
    user: PlatformAdminDep,
    ip: ClientIpDep,
    agent: UserAgentDep,
) -> RuleOut:
    flag = await _get_flag(session, key)
    _require_confirm(flag, body.confirm)

    if body.scope == "user" and await session.get(User, body.scope_ref) is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unknown user")
    if body.scope == "org" and await session.get(Organization, body.scope_ref) is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unknown organization")

    rule = (
        await session.execute(
            sa.select(FeatureFlagRule).where(
                FeatureFlagRule.flag_key == key,
                FeatureFlagRule.scope == body.scope,
                FeatureFlagRule.scope_ref == body.scope_ref,
            )
        )
    ).scalar_one_or_none()
    old = None
    if rule is None:
        rule = FeatureFlagRule(
            flag_key=key, scope=body.scope, scope_ref=body.scope_ref, enabled=body.enabled
        )
        session.add(rule)
    else:
        old = {"enabled": rule.enabled, "rolloutPercent": rule.rollout_percent}
    rule.enabled = body.enabled
    rule.rollout_percent = body.rollout_percent
    rule.reason = body.reason
    rule.updated_by = user.id
    await session.flush()

    await audit.record(
        session,
        action="flag.override_set",
        target_type="flag",
        target_id=key,
        actor_id=user.id,
        ip=ip,
        user_agent=agent,
        metadata={
            "scope": body.scope,
            "scopeRef": body.scope_ref,
            "old": old,
            "new": {"enabled": body.enabled, "rolloutPercent": body.rollout_percent},
            "reason": body.reason,
        },
    )
    await session.commit()
    request.app.state.flags.invalidate()
    _notify_kill_change(flag, user.id, body.enabled)
    return RuleOut(
        id=rule.id,
        scope=rule.scope,
        scope_ref=rule.scope_ref,
        enabled=rule.enabled,
        rollout_percent=rule.rollout_percent,
        reason=rule.reason,
        updated_by=rule.updated_by,
        updated_at=rule.updated_at,
    )


@router.delete("/flags/{key}/rules/{rule_id}", response_model=OkResponse)
async def delete_rule(
    key: str,
    rule_id: str,
    request: Request,
    session: SessionDep,
    user: PlatformAdminDep,
    ip: ClientIpDep,
    agent: UserAgentDep,
    reason: Annotated[str, Query(min_length=1, max_length=500)],
) -> OkResponse:
    rule = await session.get(FeatureFlagRule, rule_id)
    if rule is None or rule.flag_key != key:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Rule not found")
    old = {"enabled": rule.enabled, "rolloutPercent": rule.rollout_percent}
    scope, scope_ref = rule.scope, rule.scope_ref
    await session.delete(rule)
    await audit.record(
        session,
        action="flag.override_removed",
        target_type="flag",
        target_id=key,
        actor_id=user.id,
        ip=ip,
        user_agent=agent,
        metadata={"scope": scope, "scopeRef": scope_ref, "old": old, "new": None, "reason": reason},
    )
    await session.commit()
    request.app.state.flags.invalidate()
    return OkResponse()


@router.get("/flags/{key}/preview", response_model=PreviewOut)
async def preview_flag(
    key: str,
    request: Request,
    session: SessionDep,
    _: PlatformStaffDep,
    user_id: Annotated[str, Query(alias="userId", min_length=1, max_length=32)],
) -> PreviewOut:
    """Resolved value for a chosen user, so an admin can check an override before relying on it."""
    await _get_flag(session, key)
    target = await session.get(User, user_id)
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    plan = (
        await session.execute(sa.select(Organization.plan).where(Organization.id == target.org_id))
    ).scalar_one_or_none()
    ctx = EvalContext(user_id=target.id, org_id=target.org_id, plan=plan)
    enabled = await request.app.state.flags.is_enabled(session, key, ctx)
    return PreviewOut(key=key, user_id=target.id, enabled=enabled)


# ============================================================ users


class UserAdminOut(CamelModel):
    id: str
    org_id: str
    email: str
    name: str | None
    role: UserRole
    platform_role: PlatformRole
    is_active: bool
    is_suspended: bool
    suspended_reason: str | None
    last_login_at: datetime | None
    created_at: datetime


class SuspendRequest(CamelModel):
    reason: Annotated[str, Field(min_length=1, max_length=500)]


def _user_out(u: User) -> UserAdminOut:
    return UserAdminOut(
        id=u.id,
        org_id=u.org_id,
        email=u.email,
        name=u.name,
        role=u.role,
        platform_role=u.platform_role,
        is_active=u.is_active,
        is_suspended=u.is_suspended,
        suspended_reason=u.suspended_reason,
        last_login_at=u.last_login_at,
        created_at=u.created_at,
    )


@router.get("/users", response_model=Page[UserAdminOut])
async def list_users(
    session: SessionDep,
    _: PlatformStaffDep,
    q: Annotated[str | None, Query(max_length=100)] = None,
    org_id: Annotated[str | None, Query(alias="orgId", max_length=32)] = None,
    suspended: bool | None = None,
    limit: LimitQ = None,
    cursor: CursorQ = None,
) -> Page[UserAdminOut]:
    query = sa.select(User)
    if q:
        term = f"%{_like(q.strip().lower())}%"
        query = query.where(
            sa.or_(User.email.ilike(term, escape="\\"), User.name.ilike(term, escape="\\"))
        )
    if org_id:
        query = query.where(User.org_id == org_id)
    if suspended is not None:
        query = query.where(User.is_suspended.is_(suspended))

    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=User.created_at,
        id_col=User.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={"q": q, "org": org_id, "s": suspended},
    )
    return Page[UserAdminOut](items=[_user_out(r[0]) for r in rows], next_cursor=next_cursor)


async def _set_suspension(
    user_id: str,
    suspend: bool,
    reason: str,
    session: SessionDep,
    actor: PlatformAdminDep,
    ip: str | None,
    agent: str | None,
) -> UserAdminOut:
    target = await session.get(User, user_id)
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    if suspend and (target.id == actor.id or target.platform_role is not PlatformRole.NONE):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Platform staff and your own account cannot be suspended here",
        )

    was = target.is_suspended
    target.is_suspended = suspend
    target.suspended_reason = reason if suspend else None
    target.suspended_at = datetime.now(UTC) if suspend else None
    if not suspend:
        target.failed_login_count = 0
        target.locked_until = None
    revoked = 0
    if suspend:
        # Sessions end now; the access token is also refused by the per-request check.
        result = await session.execute(
            sa.update(RefreshToken)
            .where(RefreshToken.user_id == target.id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=datetime.now(UTC))
        )
        revoked = rowcount(result) or 0

    await audit.record(
        session,
        action="user.suspended" if suspend else "user.reactivated",
        target_type="user",
        target_id=target.id,
        org_id=target.org_id,
        actor_id=actor.id,
        ip=ip,
        user_agent=agent,
        metadata={
            "old": {"suspended": was},
            "new": {"suspended": suspend},
            "reason": reason,
            "sessionsRevoked": revoked,
        },
    )
    await session.commit()
    return _user_out(target)


@router.post("/users/{user_id}/suspend", response_model=UserAdminOut)
async def suspend_user(
    user_id: str,
    body: SuspendRequest,
    session: SessionDep,
    actor: PlatformAdminDep,
    ip: ClientIpDep,
    agent: UserAgentDep,
) -> UserAdminOut:
    return await _set_suspension(user_id, True, body.reason, session, actor, ip, agent)


@router.post("/users/{user_id}/reactivate", response_model=UserAdminOut)
async def reactivate_user(
    user_id: str,
    body: SuspendRequest,
    session: SessionDep,
    actor: PlatformAdminDep,
    ip: ClientIpDep,
    agent: UserAgentDep,
) -> UserAdminOut:
    return await _set_suspension(user_id, False, body.reason, session, actor, ip, agent)


class PlatformRoleRequest(CamelModel):
    platform_role: PlatformRole
    reason: Annotated[str, Field(min_length=1, max_length=500)]


@router.put("/users/{user_id}/platform-role", response_model=UserAdminOut)
async def set_platform_role(
    user_id: str,
    body: PlatformRoleRequest,
    session: SessionDep,
    actor: PlatformAdminDep,
    ip: ClientIpDep,
    agent: UserAgentDep,
) -> UserAdminOut:
    """Grant or remove a platform role. Only a PLATFORM_ADMIN, never on yourself.

    Removing the last platform admin is refused. Staff must enrol 2FA before using the role
    (``two_factor_required`` applies to every platform role).
    """
    target = await session.get(User, user_id)
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    if target.id == actor.id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "You cannot change your own role")
    old = target.platform_role
    if old is PlatformRole.PLATFORM_ADMIN and body.platform_role is not old:
        admins = (
            await session.execute(
                sa.select(sa.func.count(User.id)).where(
                    User.platform_role == PlatformRole.PLATFORM_ADMIN, User.is_active.is_(True)
                )
            )
        ).scalar_one()
        if admins <= 1:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Cannot remove the last admin")
    target.platform_role = body.platform_role
    await audit.record(
        session,
        action="user.platform_role_changed",
        target_type="user",
        target_id=target.id,
        org_id=target.org_id,
        actor_id=actor.id,
        ip=ip,
        user_agent=agent,
        metadata={
            "old": {"platformRole": old.value},
            "new": {"platformRole": body.platform_role.value},
            "reason": body.reason,
        },
    )
    await session.commit()
    return _user_out(target)


# ============================================================ activity


class ActivityOut(CamelModel):
    id: str
    created_at: datetime
    feature: str
    action: str
    actor_id: str | None
    org_id: str | None
    target_type: str
    target_id: str | None
    ip: str | None
    metadata: dict


class FeatureUsageOut(CamelModel):
    feature: str
    count: int


class UsageSummaryOut(CamelModel):
    days: int
    features: list[FeatureUsageOut]


def _feature_of(action: str) -> str:
    return action.split(".", 1)[0]


@router.get("/activity", response_model=Page[ActivityOut])
async def list_activity(
    session: SessionDep,
    _: PlatformStaffDep,
    feature: Annotated[str | None, Query(max_length=40, pattern=r"^[a-z_]+$")] = None,
    action: Annotated[str | None, Query(max_length=80)] = None,
    user_id: Annotated[str | None, Query(alias="userId", max_length=32)] = None,
    org_id: Annotated[str | None, Query(alias="orgId", max_length=32)] = None,
    limit: LimitQ = None,
    cursor: CursorQ = None,
) -> Page[ActivityOut]:
    """Audit log filtered by feature (action prefix), action, user and org. Newest first."""
    query = sa.select(AuditLog)
    if feature:
        query = query.where(AuditLog.action.like(f"{_like(feature)}.%", escape="\\"))
    if action:
        query = query.where(AuditLog.action == action)
    if user_id:
        query = query.where(AuditLog.actor_id == user_id)
    if org_id:
        query = query.where(AuditLog.org_id == org_id)

    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=AuditLog.created_at,
        id_col=AuditLog.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={"f": feature, "a": action, "u": user_id, "o": org_id},
    )
    items = [
        ActivityOut(
            id=a.id,
            created_at=a.created_at,
            feature=_feature_of(a.action),
            action=a.action,
            actor_id=a.actor_id,
            org_id=a.org_id,
            target_type=a.target_type,
            target_id=a.target_id,
            ip=a.ip,
            metadata=dict(a.metadata_json or {}),
        )
        for (a,) in rows
    ]
    return Page[ActivityOut](items=items, next_cursor=next_cursor)


@router.get("/usage", response_model=UsageSummaryOut)
async def usage_summary(
    session: SessionDep,
    _: PlatformStaffDep,
    days: Annotated[int, Query(ge=1, le=90)] = 7,
) -> UsageSummaryOut:
    """Activity counts per feature over the last ``days`` days."""
    since = datetime.now(UTC) - timedelta(days=days)
    rows = (
        await session.execute(
            sa.select(AuditLog.action, sa.func.count(AuditLog.id))
            .where(AuditLog.created_at >= since)
            .group_by(AuditLog.action)
        )
    ).all()
    totals: dict[str, int] = {}
    for action, count in rows:
        feature = _feature_of(action)
        totals[feature] = totals.get(feature, 0) + count
    return UsageSummaryOut(
        days=days,
        features=[
            FeatureUsageOut(feature=f, count=c)
            for f, c in sorted(totals.items(), key=lambda kv: (-kv[1], kv[0]))
        ],
    )
