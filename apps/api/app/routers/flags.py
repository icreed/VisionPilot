"""Client flag endpoint: resolved key to boolean map for the caller. Never exposes rules."""

from __future__ import annotations

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Request
from visionpilot_core.schema import CamelModel

from ..deps import CurrentUserDep, SessionDep, require_member
from ..models import Organization
from ..services.flags import EvalContext

router = APIRouter(prefix="/flags", tags=["flags"], dependencies=[Depends(require_member)])


class FlagMapOut(CamelModel):
    flags: dict[str, bool]


@router.get("", response_model=FlagMapOut)
@router.get("/evaluate", response_model=FlagMapOut)
async def evaluate(request: Request, session: SessionDep, user: CurrentUserDep) -> FlagMapOut:
    plan = (
        await session.execute(sa.select(Organization.plan).where(Organization.id == user.org_id))
    ).scalar_one_or_none()
    ctx = EvalContext(user_id=user.id, org_id=user.org_id, plan=plan)
    return FlagMapOut(flags=await request.app.state.flags.evaluate_all(session, ctx))
