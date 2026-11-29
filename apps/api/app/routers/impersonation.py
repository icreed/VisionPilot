"""Support impersonation: a time-boxed, read-only session acting as a customer user.

Rules, all enforced server-side:

- Only ``PLATFORM_ADMIN`` can start one, after TOTP (or recovery code) re-entry, with a reason
  and a ticket reference. The actor must have 2FA enrolled.
- The session lasts ``IMPERSONATION_TTL_SECONDS`` (15 minutes by default, 30 at most), has no
  refresh token, and is re-validated against the database on every request.
- The token carries both identities. ``deps.get_current_user`` audits every request with the
  actor, the subject and the path, and refuses writes plus the secret, step-up, billing,
  compliance and admin routes (``IMPERSONATION_BLOCKED_PREFIXES``).
- The subject is told by email and sees the session in their security history.
- Platform staff accounts and suspended or inactive users cannot be impersonated.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import Field
from visionpilot_core.enums import PlatformRole
from visionpilot_core.schema import CamelModel

from ..config import get_settings
from ..deps import (
    ClientIpDep,
    CurrentUserDep,
    PlatformAdminDep,
    SessionDep,
    UserAgentDep,
    require_flag,
    require_platform_staff,
)
from ..models import AuditLog, ImpersonationSession, User
from ..pagination import Page, paginate
from ..schemas import OkResponse
from ..security import create_impersonation_token
from ..services import accounts, audit
from ..services.email import OutboundEmail, send_safely

FLAG = "feature.impersonation"

admin_router = APIRouter(
    prefix="/admin/impersonation",
    tags=["admin"],
    dependencies=[Depends(require_flag(FLAG)), Depends(require_platform_staff)],
)
user_router = APIRouter(prefix="/auth", tags=["auth"])
history_router = APIRouter(
    prefix="/auth", tags=["auth"], dependencies=[Depends(require_flag(FLAG))]
)

LimitQ = Annotated[int | None, Query(description="Page size, default 50, max 200")]
CursorQ = Annotated[str | None, Query()]


class StartRequest(CamelModel):
    subject_user_id: Annotated[str, Field(min_length=1, max_length=32)]
    reason: Annotated[str, Field(min_length=10, max_length=500)]
    ticket: Annotated[str, Field(min_length=2, max_length=100)]
    totp_code: Annotated[str | None, Field(min_length=6, max_length=8)] = None
    recovery_code: Annotated[str | None, Field(min_length=6, max_length=32)] = None


class StartOut(CamelModel):
    session_id: str
    access_token: str
    expires_at: datetime
    subject_user_id: str
    subject_email: str


class SessionOut(CamelModel):
    id: str
    actor_id: str
    subject_id: str
    org_id: str
    reason: str
    ticket: str
    created_at: datetime
    expires_at: datetime
    ended_at: datetime | None


def _out(row: ImpersonationSession) -> SessionOut:
    return SessionOut(
        id=row.id,
        actor_id=row.actor_id,
        subject_id=row.subject_id,
        org_id=row.org_id,
        reason=row.reason,
        ticket=row.ticket,
        created_at=row.created_at,
        expires_at=row.expires_at,
        ended_at=row.ended_at,
    )


@admin_router.post("", response_model=StartOut, status_code=status.HTTP_201_CREATED)
async def start(
    body: StartRequest,
    request: Request,
    session: SessionDep,
    actor: PlatformAdminDep,
    ip: ClientIpDep,
    agent: UserAgentDep,
) -> StartOut:
    if actor.impersonator_id is not None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Cannot impersonate while impersonating")
    actor_row = await session.get(User, actor.id)
    if actor_row is None or actor_row.totp_enabled_at is None:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail={
                "code": "two_factor_required",
                "message": "Enrol two-factor authentication before impersonating.",
            },
        )
    if not (body.totp_code or body.recovery_code) or not await accounts.verify_second_factor(
        session, actor_row, totp_code=body.totp_code, recovery_code=body.recovery_code
    ):
        await audit.record(
            session,
            action="impersonation.denied",
            target_type="user",
            target_id=body.subject_user_id,
            actor_id=actor.id,
            ip=ip,
            user_agent=agent,
            metadata={"why": "second_factor"},
        )
        await session.commit()
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Second factor check failed")

    subject = await session.get(User, body.subject_user_id)
    if subject is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    if (
        subject.id == actor.id
        or subject.platform_role is not PlatformRole.NONE
        or not subject.is_active
        or subject.is_suspended
    ):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Staff, inactive, suspended users and your own account cannot be impersonated",
        )

    ttl = get_settings().IMPERSONATION_TTL_SECONDS
    row = ImpersonationSession(
        actor_id=actor.id,
        subject_id=subject.id,
        org_id=subject.org_id,
        reason=body.reason,
        ticket=body.ticket,
        expires_at=datetime.now(UTC) + timedelta(seconds=ttl),
    )
    session.add(row)
    await session.flush()
    await audit.record(
        session,
        action="impersonation.started",
        target_type="user",
        target_id=subject.id,
        org_id=subject.org_id,
        actor_id=actor.id,
        ip=ip,
        user_agent=agent,
        metadata={
            "sessionId": row.id,
            "subjectId": subject.id,
            "reason": body.reason,
            "ticket": body.ticket,
            "expiresAt": row.expires_at.isoformat(),
        },
    )
    await session.commit()
    token = create_impersonation_token(
        subject, session_id=row.id, actor_id=actor.id, ttl_seconds=ttl
    )
    await send_safely(
        request.app.state.email_sender,
        OutboundEmail(
            to=subject.email,
            subject="VisionPilot support accessed your account",
            text=(
                "A VisionPilot support engineer opened a read-only session on your account "
                f"(ticket {body.ticket}). It ends within {ttl // 60} minutes. You can review "
                "it in your security history. If you did not ask for support, contact us."
            ),
        ),
    )
    return StartOut(
        session_id=row.id,
        access_token=token,
        expires_at=row.expires_at,
        subject_user_id=subject.id,
        subject_email=subject.email,
    )


@admin_router.get("", response_model=Page[SessionOut])
async def list_sessions(
    session: SessionDep,
    limit: LimitQ = None,
    cursor: CursorQ = None,
    actor_id: Annotated[str | None, Query(alias="actorId", max_length=32)] = None,
    subject_id: Annotated[str | None, Query(alias="subjectId", max_length=32)] = None,
) -> Page[SessionOut]:
    query = sa.select(ImpersonationSession)
    if actor_id:
        query = query.where(ImpersonationSession.actor_id == actor_id)
    if subject_id:
        query = query.where(ImpersonationSession.subject_id == subject_id)
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=ImpersonationSession.created_at,
        id_col=ImpersonationSession.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={"a": actor_id, "s": subject_id},
    )
    return Page[SessionOut](items=[_out(r[0]) for r in rows], next_cursor=next_cursor)


@user_router.post("/impersonation/end", response_model=OkResponse)
async def end(session: SessionDep, user: CurrentUserDep, ip: ClientIpDep) -> OkResponse:
    """Called with the impersonation token itself to stop the session early."""
    if user.impersonation_id is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Not an impersonation session")
    row = await session.get(ImpersonationSession, user.impersonation_id)
    if row is not None and row.ended_at is None:
        row.ended_at = datetime.now(UTC)
        await audit.record(
            session,
            action="impersonation.ended",
            target_type="user",
            target_id=user.id,
            org_id=user.org_id,
            actor_id=user.impersonator_id,
            ip=ip,
            metadata={"sessionId": row.id, "subjectId": user.id},
        )
        await session.commit()
    return OkResponse()


class SecurityEventOut(CamelModel):
    id: str
    created_at: datetime
    action: str
    session_id: str | None
    ticket: str | None


_VISIBLE = ("impersonation.started", "impersonation.ended")


@history_router.get("/security-history", response_model=Page[SecurityEventOut])
async def security_history(
    session: SessionDep, user: CurrentUserDep, limit: LimitQ = None, cursor: CursorQ = None
) -> Page[SecurityEventOut]:
    """Support sessions on the caller's own account. Request-level rows stay in the admin view."""
    query = sa.select(AuditLog).where(
        AuditLog.target_type == "user",
        AuditLog.target_id == user.id,
        AuditLog.org_id == user.org_id,
        AuditLog.action.in_(_VISIBLE),
    )
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=AuditLog.created_at,
        id_col=AuditLog.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={"u": user.id},
    )
    items = [
        SecurityEventOut(
            id=a.id,
            created_at=a.created_at,
            action=a.action,
            session_id=(a.metadata_json or {}).get("sessionId"),
            ticket=(a.metadata_json or {}).get("ticket"),
        )
        for (a,) in rows
    ]
    return Page[SecurityEventOut](items=items, next_cursor=next_cursor)
