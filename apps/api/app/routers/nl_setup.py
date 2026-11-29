"""Natural-language trigger and rule drafts (P6-03).

Behind ``feature.nl_triggers`` (404 while off). Creating, confirming and discarding drafts needs
ADMIN. A draft is stored data only. The separate confirm call creates the trigger or rule, and a
draft with a hardware action needs the OWNER role and ``confirmPhysical``. Drafting is rate
limited per organisation, counts against the ``nl_drafts`` quota and is metered.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import Field
from visionpilot_core.enums import ActionType, UserRole
from visionpilot_core.schema import CamelModel

from ..deps import AdminDep, ClientIpDep, SessionDep, require_flag
from ..models import NlDraft, Organization
from ..pagination import Page, paginate
from ..services import accounts, ai_controls, audit
from ..services import nl_setup as nl
from ..services.metering import NL_DRAFTS
from .triggers import _reload_ingest

router = APIRouter(
    prefix="/nl/drafts",
    tags=["nl-setup"],
    dependencies=[Depends(require_flag(nl.FLAG))],
)


class DraftIn(CamelModel):
    text: Annotated[str, Field(min_length=5, max_length=2000)]
    #: Opt in to a draft that contains a RELAY or other hardware action.
    allow_physical: bool = False


class ConfirmIn(CamelModel):
    confirm_physical: bool = False


class DraftOut(CamelModel):
    id: str
    kind: str
    status: str
    text: str
    provider: str
    payload: dict[str, Any]
    warnings: list[str]
    needs_physical_confirm: bool
    result_id: str | None
    created_by: str | None
    created_at: datetime
    activated_at: datetime | None


def _out(row: NlDraft) -> DraftOut:
    return DraftOut(
        id=row.id,
        kind=row.kind,
        status=row.status,
        text=row.text,
        provider=row.provider,
        payload=dict(row.payload),
        warnings=[str(w) for w in row.warnings],
        needs_physical_confirm=row.needs_physical_confirm,
        result_id=row.result_id,
        created_by=row.created_by,
        created_at=row.created_at,
        activated_at=row.activated_at,
    )


def _http(exc: nl.NlError) -> HTTPException:
    return HTTPException(exc.status, exc.detail)


async def _load(session: SessionDep, org_id: str, draft_id: str) -> NlDraft:
    row = (
        await session.execute(
            sa.select(NlDraft).where(NlDraft.id == draft_id, NlDraft.org_id == org_id)
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Draft not found")
    return row


async def _plan(session: SessionDep, org_id: str) -> str | None:
    return (
        await session.execute(sa.select(Organization.plan).where(Organization.id == org_id))
    ).scalar_one_or_none()


@router.post("", response_model=DraftOut, status_code=status.HTTP_201_CREATED)
async def create_draft(
    body: DraftIn, request: Request, session: SessionDep, user: AdminDep
) -> DraftOut:
    await ai_controls.ensure_allowed(session, user.org_id)
    decision = await request.app.state.rate_limiter.check(
        f"nl-draft:{user.org_id}", nl.DRAFTS_PER_HOUR, 3600.0, fail_closed=True
    )
    if not decision.allowed:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Too many drafts. Try again later.",
            headers={"Retry-After": str(decision.retry_after or 60)},
        )
    quotas = getattr(request.app.state, "quotas", None)
    if quotas is not None:
        await quotas.enforce(session, user.org_id, NL_DRAFTS, add=1)
    provider = getattr(request.app.state, "nl_provider", None) or nl.HeuristicProvider()
    try:
        req = await nl.build_request(
            session, user.org_id, body.text, user.email, body.allow_physical
        )
        draft = await nl.create_draft(
            session,
            user.org_id,
            user.id,
            req,
            provider,
            flags=request.app.state.flags,
            plan=await _plan(session, user.org_id),
        )
    except nl.NlError as exc:
        raise _http(exc) from None
    await session.commit()
    accounting = getattr(request.app.state, "accounting", None)
    if accounting is not None:
        await accounting.meter.incr(user.org_id, NL_DRAFTS, 1)
    return _out(draft)


@router.get("", response_model=Page[DraftOut])
async def list_drafts(
    session: SessionDep,
    user: AdminDep,
    status_filter: Annotated[str | None, Query(alias="status")] = None,
    limit: Annotated[int | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[DraftOut]:
    query = sa.select(NlDraft).where(NlDraft.org_id == user.org_id)
    if status_filter:
        query = query.where(NlDraft.status == status_filter)
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=NlDraft.created_at,
        id_col=NlDraft.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={"org": user.org_id, "status": status_filter},
    )
    return Page[DraftOut](items=[_out(r[0]) for r in rows], next_cursor=next_cursor)


@router.get("/{draft_id}", response_model=DraftOut)
async def get_draft(draft_id: str, session: SessionDep, user: AdminDep) -> DraftOut:
    return _out(await _load(session, user.org_id, draft_id))


@router.post("/{draft_id}/confirm", response_model=DraftOut)
async def confirm_draft(
    draft_id: str,
    body: ConfirmIn,
    request: Request,
    session: SessionDep,
    user: AdminDep,
) -> DraftOut:
    draft = await _load(session, user.org_id, draft_id)
    if draft.kind == "trigger":
        for item in draft.payload.get("actions", []):
            await accounts.require_verified_for_message_action(
                request, session, user.id, user.org_id, ActionType(item["type"])
            )
    try:
        await nl.activate(
            session,
            draft,
            user_id=user.id,
            is_owner=user.can(UserRole.OWNER),
            confirm_physical=body.confirm_physical,
            flags=request.app.state.flags,
            plan=await _plan(session, user.org_id),
        )
    except nl.NlError as exc:
        await session.rollback()
        raise _http(exc) from None
    await session.commit()
    if draft.kind == "trigger":
        await _reload_ingest(request, draft.payload["sourceId"], user.org_id)
    return _out(draft)


@router.post("/{draft_id}/discard", response_model=DraftOut)
async def discard_draft(
    draft_id: str, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> DraftOut:
    draft = await _load(session, user.org_id, draft_id)
    if draft.status != "draft":
        raise HTTPException(
            status.HTTP_409_CONFLICT, "This draft was already confirmed or discarded"
        )
    draft.status = "discarded"
    await audit.record(
        session,
        action="nl_draft.discarded",
        target_type="nl_draft",
        target_id=draft.id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
    )
    await session.commit()
    return _out(draft)
