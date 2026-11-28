"""On-site connector registry, claim and heartbeat.

Behind ``feature.connector``; a disabled flag answers 404. Reads need MEMBER, writes ADMIN.
``/claim`` and ``/heartbeat`` are called by the connector, not a user: the first is protected by
a one-time token, the second by an HMAC signature, and both answer with one uniform error.
"""

from __future__ import annotations

from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from visionpilot_core import connector as proto
from visionpilot_core.enums import ConnectorStatus

from ..deps import AdminDep, ClientIpDep, CurrentUserDep, SessionDep, require_flag, require_member
from ..models import Connector, Organization
from ..pagination import Page, paginate
from ..schemas import (
    ConnectorClaimRequest,
    ConnectorCreate,
    ConnectorCreatedOut,
    ConnectorOut,
    OkResponse,
)
from ..services import audit
from ..services import connectors as svc
from ..services.flags import EvalContext

FLAG = "feature.connector"

router = APIRouter(
    prefix="/connectors",
    tags=["connectors"],
    dependencies=[Depends(require_member), Depends(require_flag(FLAG))],
)

#: Called by the connector itself. Not user authenticated.
agent_router = APIRouter(prefix="/connectors", tags=["connectors"])

CLAIM_LIMIT = (10, 60.0)
HEARTBEAT_LIMIT = (60, 60.0)


def _out(connector: Connector) -> ConnectorOut:
    return ConnectorOut(
        id=connector.id,
        name=connector.name,
        status=connector.status,
        online=svc.is_online(connector),
        version=connector.version,
        queue_depth=connector.queue_depth,
        capabilities=[str(c) for c in connector.capabilities or []],
        last_heartbeat_at=connector.last_heartbeat_at,
        claimed_at=connector.claimed_at,
        created_at=connector.created_at,
    )


async def _limit(request: Request, key: str, rule: tuple[int, float]) -> None:
    decision = await request.app.state.rate_limiter.check(key, rule[0], rule[1], fail_closed=False)
    if not decision.allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many requests",
            headers={"Retry-After": str(decision.retry_after)},
        )


async def _org_flag_on(request: Request, session: SessionDep, org_id: str) -> bool:
    plan = (
        await session.execute(sa.select(Organization.plan).where(Organization.id == org_id))
    ).scalar_one_or_none()
    return bool(
        await request.app.state.flags.is_enabled(
            session, FLAG, EvalContext(org_id=org_id, plan=plan)
        )
    )


# ---------------------------------------------------------------- registry


@router.get("", response_model=Page[ConnectorOut])
async def list_connectors(
    session: SessionDep,
    user: CurrentUserDep,
    limit: Annotated[int | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
    connector_status: Annotated[ConnectorStatus | None, Query(alias="status")] = None,
) -> Page[ConnectorOut]:
    query = sa.select(Connector).where(Connector.org_id == user.org_id)
    if connector_status is not None:
        query = query.where(Connector.status == connector_status)
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=Connector.created_at,
        id_col=Connector.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={"status": connector_status.value if connector_status else None},
    )
    return Page[ConnectorOut](items=[_out(r[0]) for r in rows], next_cursor=next_cursor)


@router.post("", response_model=ConnectorCreatedOut, status_code=status.HTTP_201_CREATED)
async def register_connector(
    body: ConnectorCreate, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> ConnectorCreatedOut:
    """Register a connector and return its one-time token. The token is not retrievable later."""
    connector, token = await svc.register(session, user.org_id, body.name)
    await audit.record(
        session,
        action="connector.registered",
        target_type="connector",
        target_id=connector.id,
        org_id=user.org_id,
        actor_id=user.id,
        metadata={"name": body.name},
        ip=ip,
    )
    await session.commit()
    expires = connector.registration_expires_at
    assert expires is not None
    return ConnectorCreatedOut(connector=_out(connector), token=token, expires_at=expires)


@router.post("/{connector_id}/revoke", response_model=OkResponse)
async def revoke_connector(
    connector_id: str, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> OkResponse:
    connector = await svc.load_connector(session, user.org_id, connector_id)
    if connector is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Connector not found")
    await svc.revoke(session, connector)
    await audit.record(
        session,
        action="connector.revoked",
        target_type="connector",
        target_id=connector.id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
    )
    await session.commit()
    return OkResponse(ok=True)


# ---------------------------------------------------------------- called by the connector


@agent_router.post("/claim")
async def claim_connector(
    body: ConnectorClaimRequest, request: Request, session: SessionDep, ip: ClientIpDep
) -> dict[str, object]:
    """Exchange the one-time token for the signing key, once."""
    await _limit(request, f"connector-claim:{ip or 'unknown'}", CLAIM_LIMIT)
    claimed = await svc.claim(session, body.token)
    if claimed is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invalid token")
    connector, key = claimed
    if not await _org_flag_on(request, session, connector.org_id):
        await session.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invalid token")
    await session.commit()
    return {
        "connectorId": connector.id,
        "signingKey": key,
        "heartbeatIntervalS": proto.HEARTBEAT_INTERVAL_SECONDS,
    }


@agent_router.post("/heartbeat", response_model=proto.HeartbeatReply)
async def heartbeat(
    body: proto.ConnectorHeartbeat, request: Request, session: SessionDep, ip: ClientIpDep
) -> proto.HeartbeatReply:
    # Keyed on the caller's address, never on the unauthenticated connector id, so a third party
    # cannot use up a real connector's budget.
    await _limit(request, f"connector-heartbeat:{ip or 'unknown'}", HEARTBEAT_LIMIT)
    row = (
        await session.execute(sa.select(Connector.org_id).where(Connector.id == body.connector_id))
    ).scalar_one_or_none()
    if row is None or not await _org_flag_on(request, session, row):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid heartbeat")
    result = await svc.heartbeat(session, body)
    if not isinstance(result, proto.HeartbeatReply):
        # One answer for every rejection reason, so the endpoint is not an oracle.
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid heartbeat")
    await session.commit()
    return result
