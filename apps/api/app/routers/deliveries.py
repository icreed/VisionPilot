"""Delivery log, high-consequence confirmation, and acknowledgement."""

from __future__ import annotations

import logging
from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.orm import selectinload
from visionpilot_core.enums import DeliveryStatus

from ..deps import CurrentUserDep, SessionDep, require_member
from ..models import ActionDelivery, Event
from ..pagination import paginate, set_next_cursor
from ..schemas import (
    DeliveryOut,
    OkResponse,
    TriggerActionRefOut,
    UserBriefOut,
)

log = logging.getLogger(__name__)

router = APIRouter(prefix="/deliveries", tags=["deliveries"])


def _delivery_out(delivery: ActionDelivery) -> DeliveryOut:
    return DeliveryOut(
        id=delivery.id,
        status=delivery.status,
        target=delivery.target,
        attempts=delivery.attempts,
        error=delivery.error,
        sent_at=delivery.sent_at,
        acked_at=delivery.acked_at,
        confirmed_at=delivery.confirmed_at,
        trigger_action=TriggerActionRefOut(
            type=delivery.trigger_action.type, tier=delivery.trigger_action.tier
        ),
        confirmed_by=(
            UserBriefOut(
                id=delivery.confirmed_by.id,
                name=delivery.confirmed_by.name,
                email=delivery.confirmed_by.email,
            )
            if delivery.confirmed_by
            else None
        ),
    )


@router.get("", response_model=list[DeliveryOut], dependencies=[Depends(require_member)])
async def list_deliveries(
    response: Response,
    session: SessionDep,
    user: CurrentUserDep,
    event_id: Annotated[str | None, Query(alias="eventId")] = None,
    status_filter: Annotated[DeliveryStatus | None, Query(alias="status")] = None,
    limit: Annotated[int | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> list[DeliveryOut]:
    """The delivery log, answering "was I actually notified?".

    Keyset paginated (default 50, max 200); next cursor in the ``X-Next-Cursor`` header.
    """
    query = (
        sa.select(ActionDelivery)
        .join(Event, Event.id == ActionDelivery.event_id)
        .where(Event.org_id == user.org_id)
        .options(
            selectinload(ActionDelivery.trigger_action),
            selectinload(ActionDelivery.confirmed_by),
        )
    )
    if event_id:
        query = query.where(ActionDelivery.event_id == event_id)
    if status_filter:
        query = query.where(ActionDelivery.status == status_filter)

    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=ActionDelivery.created_at,
        id_col=ActionDelivery.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={
            "org": user.org_id,
            "e": event_id,
            "s": status_filter.value if status_filter else None,
        },
    )
    set_next_cursor(response, next_cursor)
    return [_delivery_out(row[0]) for row in rows]


@router.get(
    "/awaiting-confirmation",
    response_model=list[DeliveryOut],
    dependencies=[Depends(require_member)],
)
async def awaiting_confirmation(session: SessionDep, user: CurrentUserDep) -> list[DeliveryOut]:
    """Queue of HIGH_CONSEQUENCE actions waiting on a human."""
    rows = (
        (
            await session.execute(
                sa.select(ActionDelivery)
                .join(Event, Event.id == ActionDelivery.event_id)
                .where(
                    ActionDelivery.status == DeliveryStatus.AWAITING_CONFIRMATION,
                    Event.org_id == user.org_id,
                )
                .options(
                    selectinload(ActionDelivery.trigger_action),
                    selectinload(ActionDelivery.confirmed_by),
                )
                .order_by(ActionDelivery.created_at.asc())
            )
        )
        .scalars()
        .all()
    )
    return [_delivery_out(d) for d in rows]


@router.post(
    "/{delivery_id}/confirm",
    response_model=OkResponse,
    dependencies=[Depends(require_member)],
)
async def confirm(
    delivery_id: str,
    request: Request,
    session: SessionDep,
    user: CurrentUserDep,
) -> OkResponse:
    """Authorise a high-consequence action.

    Requires an authenticated user because the audit trail must name the person who took
    responsibility — that accountability is the entire point of the tier mechanism.
    """
    orchestrator = getattr(request.app.state, "orchestrator", None)
    if orchestrator is None:
        return OkResponse(ok=False)

    ok = await orchestrator.confirm_delivery(
        session, delivery_id, user_id=user.id, org_id=user.org_id
    )
    await session.commit()
    return OkResponse(ok=ok)


@router.post("/{delivery_id}/ack", response_model=OkResponse)
async def acknowledge(delivery_id: str, request: Request, session: SessionDep) -> OkResponse:
    """Acknowledge an alert, stopping escalation.

    Unauthenticated because the link is opened from an email or SMS on a phone that may have no
    session. The delivery id is unguessable and acknowledging is a non-destructive, idempotent
    act, so unguessability is adequate here — a stolen link can silence one alert, not read
    footage or change configuration.
    """
    orchestrator = getattr(request.app.state, "orchestrator", None)
    if orchestrator is None:
        return OkResponse(ok=False)

    ok = await orchestrator.acknowledge(session, delivery_id)
    await session.commit()
    return OkResponse(ok=ok)
