"""Team invites. Admins invite by email with a role; the token is single use and hashed."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import Field
from visionpilot_core.enums import TokenPurpose, UserRole
from visionpilot_core.schema import CamelModel

from ..config import get_settings
from ..deps import AdminDep, ClientIpDep, SessionDep, require_flag
from ..models import OneTimeToken
from ..pagination import Page, paginate
from ..schemas import OkResponse
from ..services import accounts, audit
from ..services.email import OutboundEmail, send_safely

log = logging.getLogger(__name__)

router = APIRouter(
    prefix="/invites",
    tags=["invites"],
    dependencies=[Depends(require_flag("feature.invites"))],
)


class InviteCreate(CamelModel):
    email: Annotated[
        str, Field(min_length=3, max_length=320, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    ]
    role: UserRole = UserRole.MEMBER


class InviteOut(CamelModel):
    id: str
    email: str
    role: UserRole
    status: str
    expires_at: datetime
    created_at: datetime


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _out(row: OneTimeToken) -> InviteOut:
    if row.used_at is not None:
        state = "used"
    elif _aware(row.expires_at) <= datetime.now(UTC):
        state = "expired"
    else:
        state = "pending"
    return InviteOut(
        id=row.id,
        email=row.email or "",
        role=row.role or UserRole.MEMBER,
        status=state,
        expires_at=row.expires_at,
        created_at=row.created_at,
    )


@router.get("", response_model=Page[InviteOut])
async def list_invites(
    session: SessionDep,
    user: AdminDep,
    limit: Annotated[int | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[InviteOut]:
    query = sa.select(OneTimeToken).where(
        OneTimeToken.org_id == user.org_id, OneTimeToken.purpose == TokenPurpose.INVITE
    )
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=OneTimeToken.created_at,
        id_col=OneTimeToken.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
    )
    return Page[InviteOut](items=[_out(r[0]) for r in rows], next_cursor=next_cursor)


@router.post("", response_model=InviteOut, status_code=status.HTTP_201_CREATED)
async def create_invite(
    body: InviteCreate, request: Request, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> InviteOut:
    if body.role is UserRole.OWNER and not user.can(UserRole.OWNER):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Only an owner can invite an owner"
        )
    email = body.email.strip().lower()
    # Close any open invite for this address in this org so only the newest link works.
    await session.execute(
        sa.update(OneTimeToken)
        .where(
            OneTimeToken.org_id == user.org_id,
            OneTimeToken.purpose == TokenPurpose.INVITE,
            OneTimeToken.email == email,
            OneTimeToken.used_at.is_(None),
        )
        .values(used_at=datetime.now(UTC))
    )
    raw, row = await accounts.create_token(
        session,
        TokenPurpose.INVITE,
        ttl_seconds=get_settings().INVITE_TTL_SECONDS,
        org_id=user.org_id,
        email=email,
        role=body.role,
        created_by=user.id,
    )
    await audit.record(
        session,
        action="invite.created",
        target_type="invite",
        target_id=row.id,
        org_id=user.org_id,
        actor_id=user.id,
        metadata={"email": email, "role": body.role.value},
        ip=ip,
    )
    await session.commit()
    link = f"{get_settings().WEB_BASE_URL.rstrip('/')}/invite#token={raw}"
    await send_safely(
        request.app.state.email_sender,
        OutboundEmail(
            to=email,
            subject="You have been invited to VisionPilot",
            text=f"Accept your invite within 7 days:\n\n{link}\n",
        ),
    )
    return _out(row)


@router.delete("/{invite_id}", response_model=OkResponse)
async def revoke_invite(
    invite_id: str, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> OkResponse:
    result = await session.execute(
        sa.update(OneTimeToken)
        .where(
            OneTimeToken.id == invite_id,
            OneTimeToken.org_id == user.org_id,
            OneTimeToken.purpose == TokenPurpose.INVITE,
            OneTimeToken.used_at.is_(None),
        )
        .values(used_at=datetime.now(UTC))
    )
    if result.rowcount != 1:  # type: ignore[attr-defined]
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invite not found")
    await audit.record(
        session,
        action="invite.revoked",
        target_type="invite",
        target_id=invite_id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
    )
    await session.commit()
    return OkResponse()
