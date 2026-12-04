"""Admin AI activity view with per-org spend cap and disable (X-15, AI features row).

One row per organization: feedback volume, detectors, embeddings and the month's model and
embedding cost against the org's cap. Metadata and counts only, no prompts, summaries or
vectors. Any platform role can read. Changing the cap or the disable switch needs
``PLATFORM_ADMIN`` and a written reason, and writes an audit row with the old and new value.
Gated by ``feature.admin_activity_views``. Cursor paginated ``{items, nextCursor}``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import Field
from visionpilot_core.schema import CamelModel

from ..deps import (
    ClientIpDep,
    PlatformAdminDep,
    PlatformStaffDep,
    SessionDep,
    UserAgentDep,
    require_flag,
    require_platform_staff,
)
from ..models import CustomDetector, Feedback, Organization, User
from ..pagination import Page, paginate
from ..services import ai_controls, audit

VIEWS_FLAG = "feature.admin_activity_views"
#: Largest cap accepted: 1,000,000 US dollars, in millionths.
MAX_CAP_MICROS = 1_000_000_000_000

router = APIRouter(
    prefix="/admin/ai",
    tags=["admin"],
    dependencies=[Depends(require_flag(VIEWS_FLAG)), Depends(require_platform_staff)],
)


class AiOrgRow(CamelModel):
    org_id: str
    name: str
    created_at: datetime
    ai_disabled: bool
    spend_cap_micros: int | None
    feedback_count: int
    detectors: int
    published_detectors: int
    embeddings: int
    model_cost_micros: int
    embedding_cost_micros: int
    spend_micros: int
    over_cap: bool


class CapBody(CamelModel):
    #: Monthly cap in millionths of a US dollar. ``None`` removes the cap.
    spend_cap_micros: Annotated[int, Field(ge=0, le=MAX_CAP_MICROS)] | None
    reason: Annotated[str, Field(min_length=3, max_length=500)]


class DisableBody(CamelModel):
    reason: Annotated[str, Field(min_length=3, max_length=500)]


async def _counts(session: SessionDep, org_ids: list[str]) -> dict[str, dict[str, int]]:
    out = {o: {"feedback": 0, "detectors": 0, "published": 0} for o in org_ids}
    if not org_ids:
        return out
    # Feedback has no org column; it belongs to the org of the user who gave it.
    for org_id, n in await session.execute(
        sa.select(User.org_id, sa.func.count(Feedback.id))
        .join(User, User.id == Feedback.user_id)
        .where(User.org_id.in_(org_ids))
        .group_by(User.org_id)
    ):
        out[org_id]["feedback"] = int(n)
    for org_id, n, pub in await session.execute(
        sa.select(
            CustomDetector.org_id,
            sa.func.count(CustomDetector.id),
            sa.func.sum(sa.case((CustomDetector.status == "published", 1), else_=0)),
        )
        .where(CustomDetector.org_id.in_(org_ids))
        .group_by(CustomDetector.org_id)
    ):
        out[org_id]["detectors"] = int(n)
        out[org_id]["published"] = int(pub or 0)
    return out


async def _rows(session: SessionDep, orgs: list[Organization]) -> list[AiOrgRow]:
    ids = [o.id for o in orgs]
    counts = await _counts(session, ids)
    spend = await ai_controls.spend_micros(session, ids)
    items = []
    for o in orgs:
        s = spend[o.id]
        total = s["model"] + s["embedding"]
        items.append(
            AiOrgRow(
                org_id=o.id,
                name=o.name,
                created_at=o.created_at,
                ai_disabled=o.ai_disabled,
                spend_cap_micros=o.ai_spend_cap_micros,
                feedback_count=counts[o.id]["feedback"],
                detectors=counts[o.id]["detectors"],
                published_detectors=counts[o.id]["published"],
                embeddings=s["embeddings"],
                model_cost_micros=s["model"],
                embedding_cost_micros=s["embedding"],
                spend_micros=total,
                over_cap=o.ai_spend_cap_micros is not None and total >= o.ai_spend_cap_micros,
            )
        )
    return items


def _like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@router.get("/orgs", response_model=Page[AiOrgRow])
async def list_ai_orgs(
    session: SessionDep,
    _: PlatformStaffDep,
    q: Annotated[str | None, Query(max_length=100)] = None,
    disabled: bool | None = None,
    capped: bool | None = None,
    limit: Annotated[int | None, Query(description="Page size, default 50, max 200")] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[AiOrgRow]:
    query = sa.select(Organization)
    if q:
        query = query.where(
            sa.func.lower(Organization.name).like(f"%{_like(q.strip().lower())}%", escape="\\")
        )
    if disabled is not None:
        query = query.where(Organization.ai_disabled.is_(disabled))
    if capped is not None:
        cap = Organization.ai_spend_cap_micros
        query = query.where(cap.is_not(None) if capped else cap.is_(None))
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=Organization.created_at,
        id_col=Organization.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={"q": q, "d": disabled, "c": capped},
    )
    items = await _rows(session, [r[0] for r in rows])
    return Page[AiOrgRow](items=items, next_cursor=next_cursor)


async def _org(session: SessionDep, org_id: str) -> Organization:
    org = await session.get(Organization, org_id)
    if org is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    return org


@router.put("/orgs/{org_id}/spend-cap", response_model=AiOrgRow)
async def set_spend_cap(
    org_id: str,
    body: CapBody,
    session: SessionDep,
    actor: PlatformAdminDep,
    ip: ClientIpDep,
    agent: UserAgentDep,
) -> AiOrgRow:
    org = await _org(session, org_id)
    old = org.ai_spend_cap_micros
    org.ai_spend_cap_micros = body.spend_cap_micros
    await audit.record(
        session,
        action="ai.spend_cap_changed",
        target_type="organization",
        target_id=org.id,
        org_id=org.id,
        actor_id=actor.id,
        ip=ip,
        user_agent=agent,
        metadata={
            "old": {"spendCapMicros": old},
            "new": {"spendCapMicros": body.spend_cap_micros},
            "reason": body.reason,
        },
    )
    await session.commit()
    return (await _rows(session, [org]))[0]


async def _set_disabled(
    session: SessionDep,
    org_id: str,
    value: bool,
    reason: str,
    actor: PlatformAdminDep,
    ip: str | None,
    agent: str | None,
) -> AiOrgRow:
    org = await _org(session, org_id)
    old = org.ai_disabled
    org.ai_disabled = value
    await audit.record(
        session,
        action="ai.disabled" if value else "ai.enabled",
        target_type="organization",
        target_id=org.id,
        org_id=org.id,
        actor_id=actor.id,
        ip=ip,
        user_agent=agent,
        metadata={"old": {"aiDisabled": old}, "new": {"aiDisabled": value}, "reason": reason},
    )
    await session.commit()
    return (await _rows(session, [org]))[0]


@router.post("/orgs/{org_id}/disable", response_model=AiOrgRow)
async def disable_ai(
    org_id: str,
    body: DisableBody,
    session: SessionDep,
    actor: PlatformAdminDep,
    ip: ClientIpDep,
    agent: UserAgentDep,
) -> AiOrgRow:
    return await _set_disabled(session, org_id, True, body.reason, actor, ip, agent)


@router.post("/orgs/{org_id}/enable", response_model=AiOrgRow)
async def enable_ai(
    org_id: str,
    body: DisableBody,
    session: SessionDep,
    actor: PlatformAdminDep,
    ip: ClientIpDep,
    agent: UserAgentDep,
) -> AiOrgRow:
    return await _set_disabled(session, org_id, False, body.reason, actor, ip, agent)
