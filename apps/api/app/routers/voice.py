"""Consent records for voice calls.

Behind ``feature.voice`` (404 while off). A call is only placed to a number with an active
record here, so the organisation has written evidence of who agreed and how. Admins create and
revoke records. Revoking keeps the row (it is evidence) and stops calls immediately.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import Field, field_validator
from visionpilot_core.schema import CamelModel

from ..deps import AdminDep, ClientIpDep, SessionDep, require_flag, require_member
from ..models import VoiceConsent
from ..pagination import Page, paginate
from ..services import audit

FLAG = "feature.voice"

router = APIRouter(
    prefix="/voice/consents",
    tags=["voice"],
    dependencies=[Depends(require_member), Depends(require_flag(FLAG))],
)


class ConsentCreate(CamelModel):
    phone: str
    holder_name: str = Field(min_length=1, max_length=200)
    evidence: str = Field(
        min_length=3,
        max_length=500,
        description="How consent was given, e.g. 'Signed form 2026-09-01' or 'Verbal, recorded'.",
    )
    #: Must be true. Forces the admin to state they actually hold consent.
    confirm_consent_obtained: bool

    @field_validator("phone")
    @classmethod
    def _e164(cls, value: str) -> str:
        value = value.strip()
        if not re.fullmatch(r"\+[1-9]\d{6,14}", value):
            raise ValueError("must be an international number such as +2348012345678")
        return value


class ConsentOut(CamelModel):
    id: str
    phone: str
    holder_name: str
    evidence: str
    granted_at: datetime
    granted_by_id: str | None
    revoked_at: datetime | None


def _out(row: VoiceConsent) -> ConsentOut:
    return ConsentOut(
        id=row.id,
        phone=row.phone,
        holder_name=row.holder_name,
        evidence=row.evidence,
        granted_at=row.granted_at,
        granted_by_id=row.granted_by_id,
        revoked_at=row.revoked_at,
    )


@router.get("", response_model=Page[ConsentOut])
async def list_consents(
    session: SessionDep,
    user: AdminDep,
    active_only: bool = False,
    limit: Annotated[int | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[ConsentOut]:
    query = sa.select(VoiceConsent).where(VoiceConsent.org_id == user.org_id)
    if active_only:
        query = query.where(VoiceConsent.revoked_at.is_(None))
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=VoiceConsent.created_at,
        id_col=VoiceConsent.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={"org": user.org_id, "active": active_only or None},
    )
    return Page[ConsentOut](items=[_out(r[0]) for r in rows], next_cursor=next_cursor)


@router.post("", response_model=ConsentOut, status_code=status.HTTP_201_CREATED)
async def grant_consent(
    body: ConsentCreate, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> ConsentOut:
    if not body.confirm_consent_obtained:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Confirm that you hold this person's consent to be called",
        )
    active = (
        await session.execute(
            sa.select(VoiceConsent.id).where(
                VoiceConsent.org_id == user.org_id,
                VoiceConsent.phone == body.phone,
                VoiceConsent.revoked_at.is_(None),
            )
        )
    ).first()
    if active is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="This number already has active consent"
        )
    row = VoiceConsent(
        org_id=user.org_id,
        phone=body.phone,
        holder_name=body.holder_name,
        evidence=body.evidence,
        granted_by_id=user.id,
    )
    session.add(row)
    await session.flush()
    await audit.record(
        session,
        action="voice.consent_granted",
        target_type="voice_consent",
        target_id=row.id,
        org_id=user.org_id,
        actor_id=user.id,
        metadata={"phone": body.phone},
        ip=ip,
    )
    await session.commit()
    return _out(row)


@router.delete("/{consent_id}", response_model=ConsentOut)
async def revoke_consent(
    consent_id: str, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> ConsentOut:
    row = (
        await session.execute(
            sa.select(VoiceConsent).where(
                VoiceConsent.id == consent_id, VoiceConsent.org_id == user.org_id
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    if row.revoked_at is None:
        row.revoked_at = datetime.now(UTC)
        row.revoked_by_id = user.id
        await audit.record(
            session,
            action="voice.consent_revoked",
            target_type="voice_consent",
            target_id=row.id,
            org_id=user.org_id,
            actor_id=user.id,
            metadata={"phone": row.phone},
            ip=ip,
        )
        await session.commit()
    return _out(row)
