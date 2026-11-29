"""On-site connector registry, claim and heartbeat.

Behind ``feature.connector``; a disabled flag answers 404. Reads need MEMBER, writes ADMIN.
``/claim`` and ``/heartbeat`` are called by the connector, not a user: the first is protected by
a one-time token, the second by an HMAC signature, and both answer with one uniform error.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from datetime import UTC, datetime, timedelta
from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from visionpilot_core import connector as proto
from visionpilot_core.constants import StorageKeys, Streams
from visionpilot_core.contracts import CandidateFrame, Schedule
from visionpilot_core.devices.protocol import Rejection
from visionpilot_core.enums import ConnectorStatus
from visionpilot_core.media import jpeg_dimensions
from visionpilot_core.schedule import is_within_schedule

from ..deps import AdminDep, ClientIpDep, CurrentUserDep, SessionDep, require_flag, require_member
from ..models import Connector, ConnectorClip, ConnectorDiscovery, Event, Organization, Trigger
from ..pagination import Page, clamp_limit, paginate
from ..schemas import (
    ConnectorClaimRequest,
    ConnectorCreate,
    ConnectorCreatedOut,
    ConnectorOut,
    DeviceKeyRotatedOut,
    DiscoveredCameraOut,
    DiscoveryOut,
    DiscoveryRequestBody,
    OkResponse,
)
from ..services import audit, compliance, onvif
from ..services import connectors as svc
from ..services import devices as device_svc
from ..services.flags import EvalContext

FLAG = "feature.connector"
KEYS_FLAG = "feature.connector_device_keys"
CLIPS_FLAG = "feature.connector_clips"
DISCOVERY_FLAG = "feature.connector_discovery"

router = APIRouter(
    prefix="/connectors",
    tags=["connectors"],
    dependencies=[Depends(require_member), Depends(require_flag(FLAG))],
)

#: Called by the connector itself. Not user authenticated.
agent_router = APIRouter(prefix="/connectors", tags=["connectors"])

CLAIM_LIMIT = (10, 60.0)
HEARTBEAT_LIMIT = (60, 60.0)
POLL_LIMIT = (120, 60.0)
STATE_LIMIT = (120, 60.0)
#: The signature covers the body hash, so the body is read before it can be checked. This
#: per-IP budget bounds what an unauthenticated caller can make the API read (2 MB each).
FRAME_LIMIT = (300, 60.0)
KEYS_LIMIT = (30, 60.0)
CLIP_LIMIT = (30, 60.0)
DISCOVERY_AGENT_LIMIT = (120, 60.0)
DISCOVERY_REQUEST_LIMIT = (6, 60.0)
#: Oldest queued device report the cloud will accept from a connector, in seconds.
MAX_QUEUED_STATE_AGE = 24 * 3600

log = logging.getLogger(__name__)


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


async def _org_flag_on(
    request: Request, session: SessionDep, org_id: str, flag: str = FLAG
) -> bool:
    plan = (
        await session.execute(sa.select(Organization.plan).where(Organization.id == org_id))
    ).scalar_one_or_none()
    return bool(
        await request.app.state.flags.is_enabled(
            session, flag, EvalContext(org_id=org_id, plan=plan)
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


@router.post(
    "/{connector_id}/devices/{device_id}/rotate-key",
    response_model=DeviceKeyRotatedOut,
    dependencies=[Depends(require_flag(KEYS_FLAG))],
)
async def rotate_device_key(
    connector_id: str, device_id: str, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> DeviceKeyRotatedOut:
    """Issue a new key for a device bound to this connector. The old key overlaps for 24 h.

    The connector picks the new key up on its next key sync. The device itself must be given
    the key (it is shown once here) before the overlap ends. Keys are never written to logs.
    """
    connector = await svc.load_connector(session, user.org_id, connector_id)
    device = await device_svc.load_device(session, user.org_id, device_id)
    if connector is None or device is None or device.connector_id != connector.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Device not found")
    try:
        new_key = device_svc.rotate_signing_key(device)
    except device_svc.DeviceError:
        raise HTTPException(status.HTTP_409_CONFLICT, "Device has no credentials") from None
    expires = device.previous_key_expires_at
    assert expires is not None
    await audit.record(
        session,
        action="connector.device_key_rotated",
        target_type="device",
        target_id=device.id,
        org_id=user.org_id,
        actor_id=user.id,
        metadata={"connector_id": connector.id, "key_version": device.key_version},
        ip=ip,
    )
    await session.commit()
    return DeviceKeyRotatedOut(
        device_id=device.id,
        key_version=device.key_version,
        signing_key=new_key,
        previous_key_expires_at=expires,
    )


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


# ---------------------------------------------------------------- ONVIF discovery via connector


def _discovery_out(row: ConnectorDiscovery) -> DiscoveryOut:
    return DiscoveryOut(
        id=row.id,
        connector_id=row.connector_id,
        status=row.status,
        listen_seconds=row.listen_seconds,
        result_count=row.result_count,
        created_at=row.created_at,
        completed_at=row.completed_at,
        expires_at=row.expires_at,
    )


async def _load_discovery(
    session: SessionDep, org_id: str, connector_id: str, discovery_id: str
) -> ConnectorDiscovery:
    """Org and connector scoped in the query, so a foreign id looks like a missing one."""
    row = (
        await session.execute(
            sa.select(ConnectorDiscovery).where(
                ConnectorDiscovery.id == discovery_id,
                ConnectorDiscovery.connector_id == connector_id,
                ConnectorDiscovery.org_id == org_id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Discovery not found")
    return row


@router.post(
    "/{connector_id}/discovery",
    response_model=DiscoveryOut,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_flag(DISCOVERY_FLAG))],
)
async def request_discovery(
    connector_id: str,
    request: Request,
    session: SessionDep,
    user: AdminDep,
    ip: ClientIpDep,
    body: DiscoveryRequestBody | None = None,
) -> DiscoveryOut:
    """Ask the connector to run a WS-Discovery scan on its site network.

    The scan is delivered on the connector's next poll in a signed reply; poll the returned id
    for the status and read the cameras once it is ``completed``.
    """
    await _limit(request, f"connector-discovery:{user.org_id}", DISCOVERY_REQUEST_LIMIT)
    connector = await svc.load_connector(session, user.org_id, connector_id)
    if connector is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Connector not found")
    if connector.status is not ConnectorStatus.ACTIVE:
        raise HTTPException(status.HTTP_409_CONFLICT, "Connector is not active")
    row = await svc.request_discovery(
        session,
        connector,
        user.id,
        listen_seconds=body.listen_seconds if body else 3,
    )
    if row is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "A discovery is already in progress")
    await audit.record(
        session,
        action="connector.discovery_requested",
        target_type="connector",
        target_id=connector.id,
        org_id=user.org_id,
        actor_id=user.id,
        metadata={"discovery_id": row.id, "listen_seconds": row.listen_seconds},
        ip=ip,
    )
    await session.commit()
    return _discovery_out(row)


@router.get(
    "/{connector_id}/discovery",
    response_model=Page[DiscoveryOut],
    dependencies=[Depends(require_flag(DISCOVERY_FLAG))],
)
async def list_discoveries(
    connector_id: str,
    session: SessionDep,
    user: CurrentUserDep,
    limit: Annotated[int | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[DiscoveryOut]:
    if await svc.load_connector(session, user.org_id, connector_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Connector not found")
    query = sa.select(ConnectorDiscovery).where(
        ConnectorDiscovery.org_id == user.org_id, ConnectorDiscovery.connector_id == connector_id
    )
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=ConnectorDiscovery.created_at,
        id_col=ConnectorDiscovery.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={"connector": connector_id},
    )
    return Page[DiscoveryOut](items=[_discovery_out(r[0]) for r in rows], next_cursor=next_cursor)


@router.get(
    "/{connector_id}/discovery/{discovery_id}",
    response_model=DiscoveryOut,
    dependencies=[Depends(require_flag(DISCOVERY_FLAG))],
)
async def get_discovery(
    connector_id: str, discovery_id: str, session: SessionDep, user: CurrentUserDep
) -> DiscoveryOut:
    await svc.expire_discoveries(session, connector_id)
    await session.commit()
    return _discovery_out(await _load_discovery(session, user.org_id, connector_id, discovery_id))


@router.get(
    "/{connector_id}/discovery/{discovery_id}/cameras",
    response_model=Page[DiscoveredCameraOut],
    dependencies=[Depends(require_flag(DISCOVERY_FLAG))],
)
async def discovery_cameras(
    connector_id: str,
    discovery_id: str,
    session: SessionDep,
    user: CurrentUserDep,
    limit: Annotated[int | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[DiscoveredCameraOut]:
    """Cameras the scan found, keyset paged by address like the local discovery endpoint."""
    row = await _load_discovery(session, user.org_id, connector_id, discovery_id)
    cameras = [
        onvif.DiscoveredCamera(
            address=str(item["address"]),
            xaddrs=tuple(item["xaddrs"]),
            urn=item.get("urn"),
            name=item.get("name"),
            hardware=item.get("hardware"),
            location=item.get("location"),
        )
        for item in row.results or []
    ]
    try:
        chunk, next_cursor = onvif.page(cameras, after=cursor, limit=clamp_limit(limit))
    except ValueError:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid cursor") from None
    return Page[DiscoveredCameraOut](
        items=[
            DiscoveredCameraOut(
                address=c.address,
                xaddrs=list(c.xaddrs),
                urn=c.urn,
                name=c.name,
                hardware=c.hardware,
                location=c.location,
            )
            for c in chunk
        ],
        next_cursor=next_cursor,
    )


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
        "orgId": connector.org_id,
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


async def _gate(
    request: Request, session: SessionDep, connector_id: str, *extra_flags: str
) -> None:
    """Common precheck: unknown connector or flag off for its org answers one uniform 401."""
    org_id = (
        await session.execute(sa.select(Connector.org_id).where(Connector.id == connector_id))
    ).scalar_one_or_none()
    if org_id is None or not await _org_flag_on(request, session, org_id):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid request")
    for flag in extra_flags:
        if not await _org_flag_on(request, session, org_id, flag):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid request")


@agent_router.post("/device-keys", response_model=proto.DeviceKeysReply)
async def device_keys(
    body: proto.DeviceKeysRequest, request: Request, session: SessionDep, ip: ClientIpDep
) -> proto.DeviceKeysReply:
    """Keys of this connector's devices, sealed per connector, paginated by device id."""
    await _limit(request, f"connector-keys:{ip or 'unknown'}", KEYS_LIMIT)
    await _gate(request, session, body.connector_id, KEYS_FLAG)
    result = await svc.distribute_device_keys(session, body)
    if not isinstance(result, proto.DeviceKeysReply):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid request")
    await session.commit()
    return result


@agent_router.post("/commands/poll", response_model=proto.CommandPollReply)
async def poll_commands(
    body: proto.CommandPoll, request: Request, session: SessionDep, ip: ClientIpDep
) -> proto.CommandPollReply:
    """Outbound command channel: the connector asks, the cloud never connects to the site."""
    await _limit(request, f"connector-poll:{ip or 'unknown'}", POLL_LIMIT)
    await _gate(request, session, body.connector_id)
    result = await svc.poll_commands(session, body)
    if not isinstance(result, proto.CommandPollReply):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid request")
    await session.commit()
    return result


@agent_router.post("/discovery/poll", response_model=proto.DiscoveryPollReply)
async def poll_discovery(
    body: proto.DiscoveryPoll, request: Request, session: SessionDep, ip: ClientIpDep
) -> proto.DiscoveryPollReply:
    """Scans the cloud wants this connector to run. The reply is signed like a command poll."""
    await _limit(request, f"connector-discovery-poll:{ip or 'unknown'}", DISCOVERY_AGENT_LIMIT)
    await _gate(request, session, body.connector_id, DISCOVERY_FLAG)
    result = await svc.poll_discovery(session, body)
    if not isinstance(result, proto.DiscoveryPollReply):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid request")
    await session.commit()
    return result


@agent_router.post("/discovery/results", response_model=proto.DiscoveryReceipt)
async def upload_discovery_results(
    body: proto.DiscoveryResults, request: Request, session: SessionDep, ip: ClientIpDep
) -> proto.DiscoveryReceipt:
    """Scan results from the site. Sanitised again here before anything is stored."""
    await _limit(request, f"connector-discovery-up:{ip or 'unknown'}", DISCOVERY_AGENT_LIMIT)
    await _gate(request, session, body.connector_id, DISCOVERY_FLAG)
    result = await svc.accept_discovery_results(session, body)
    if not isinstance(result, proto.DiscoveryReceipt):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid request")
    if result.accepted:
        org_id = (
            await session.execute(
                sa.select(Connector.org_id).where(Connector.id == body.connector_id)
            )
        ).scalar_one()
        await audit.record(
            session,
            action="connector.discovery_completed",
            target_type="connector",
            target_id=body.connector_id,
            org_id=org_id,
            metadata={"discovery_id": body.request_id, "cameras": result.accepted},
        )
    await session.commit()
    return result


@agent_router.post("/state", response_model=proto.StateReceipt)
async def upload_state(
    body: proto.StateBatch, request: Request, session: SessionDep, ip: ClientIpDep
) -> proto.StateReceipt:
    """Queued device state from the site. Each message is still verified against the device key."""
    await _limit(request, f"connector-state:{ip or 'unknown'}", STATE_LIMIT)
    await _gate(request, session, body.connector_id)
    result = await svc.accept_state(session, body)
    if isinstance(result, Rejection):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid request")
    receipt, allowed = result
    await session.commit()
    now = datetime.now(UTC)
    for item in allowed:
        await request.app.state.devices.handle_message(
            item.topic, item.payload.encode(), received_at=_attested_time(item.received_at, now)
        )
    return receipt


def _attested_time(received_at: int, now: datetime) -> datetime | None:
    """Connector-attested receive time, or None (judge by arrival) when it is not plausible.

    The connector is authenticated and the device signature plus replay guard still apply, so
    the claim only widens the freshness window for queued state, up to MAX_QUEUED_STATE_AGE.
    A time in the future or older than the cap is ignored.
    """
    age = now.timestamp() - received_at
    if age < -proto.MAX_SKEW_SECONDS or age > MAX_QUEUED_STATE_AGE:
        return None
    return datetime.fromtimestamp(min(received_at, int(now.timestamp())), tz=UTC)


async def _read_capped(request: Request, limit: int) -> bytes | None:
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > limit:
        return None
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > limit:
            return None
    return bytes(body)


@agent_router.post("/frames/{source_id}")
async def upload_frame(
    source_id: str, request: Request, session: SessionDep, ip: ClientIpDep
) -> JSONResponse:
    """Selected frame from a connector camera, entering the same pipeline as ingest frames."""
    await _limit(request, f"connector-frame:{ip or 'unknown'}", FRAME_LIMIT)
    headers = request.headers
    connector_id = headers.get(proto.FRAME_HEADER_CONNECTOR, "")
    signature = headers.get(proto.FRAME_HEADER_SIGNATURE, "")
    try:
        ts = int(headers.get(proto.FRAME_HEADER_TS, ""))
        motion = float(headers.get(proto.FRAME_HEADER_MOTION, "0"))
    except ValueError:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid request") from None
    if not 0.0 <= motion <= 1.0:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid request")
    await _gate(request, session, connector_id)
    found = await svc.frame_auth(session, connector_id, source_id)
    if found is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid request")
    connector, source, key = found
    # Authenticate before buffering anything: the signature covers the claimed SHA-256 of the
    # body, so it is checked from headers alone, along with the clock and the declared size.
    # The body is then read under a streaming cap and its digest must equal the signed one.
    if abs(ts - proto.epoch()) > proto.MAX_SKEW_SECONDS:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid request")
    digest = headers.get(proto.FRAME_HEADER_SHA256, "").lower()
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid request")
    declared = headers.get("content-length", "")
    if not declared.isdigit():
        raise HTTPException(status.HTTP_411_LENGTH_REQUIRED, "Length required")
    if int(declared) > proto.MAX_FRAME_BYTES:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "Frame too large")
    if (
        proto.verify_frame_header(
            key,
            connector_id=connector.id,
            source_id=source_id,
            ts=ts,
            signature=signature,
            sha256=digest,
            motion=motion,
        )
        is not None
    ):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid request")
    body = await _read_capped(request, proto.MAX_FRAME_BYTES)
    if body is None:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "Frame too large")
    if not hmac.compare_digest(hashlib.sha256(body).hexdigest(), digest):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid request")
    # One use per signature inside the skew window. Fails closed if the store is down.
    try:
        fresh = await request.app.state.bus.client.set(
            f"vp:connector-frame:{signature}", 1, nx=True, ex=proto.MAX_SKEW_SECONDS * 2
        )
    except Exception:  # noqa: BLE001 - any store failure must not let a replay through
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Try again") from None
    if not fresh:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid request")
    size = jpeg_dimensions(body)
    if size is None:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "Not a JPEG")

    captured = datetime.fromtimestamp(ts, tz=UTC)
    triggers = (
        await session.execute(
            sa.select(Trigger.id, Trigger.schedule).where(
                Trigger.source_id == source.id, Trigger.enabled.is_(True)
            )
        )
    ).all()
    trigger_ids = [
        trigger_id
        for trigger_id, schedule in triggers
        if is_within_schedule(
            Schedule.model_validate(schedule) if schedule else None, captured, source.timezone
        )
    ]
    source.last_frame_at = datetime.now(UTC)
    await session.commit()
    if not trigger_ids:
        # Nothing to evaluate: do not pay for storage or GPU.
        return JSONResponse({"accepted": False, "reason": "no_active_triggers"}, status_code=202)
    # Frames drained after an outage share a signing second. A per-second counter gives each
    # its own object key instead of letting later frames overwrite earlier ones.
    try:
        seq_key = f"vp:connector-frame-seq:{source.id}:{ts}"
        seq = int(await request.app.state.bus.client.incr(seq_key))
        await request.app.state.bus.client.expire(seq_key, 30)
    except Exception:  # noqa: BLE001
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Try again") from None
    captured_ms = ts * 1000 + min(seq - 1, 999)
    frame_key = StorageKeys.candidate_frame(source.id, captured_ms)
    await request.app.state.storage.put_bytes(frame_key, body, "image/jpeg")
    await request.app.state.bus.publish(
        Streams.CANDIDATES,
        CandidateFrame(
            source_id=source.id,
            org_id=source.org_id,
            captured_at_ms=captured_ms,
            frame_key=frame_key,
            frame_width=size[0],
            frame_height=size[1],
            motion_score=motion,
            trigger_ids=trigger_ids,
        ),
    )
    return JSONResponse({"accepted": True}, status_code=202)


@agent_router.post("/clips/{source_id}")
async def upload_clip(
    source_id: str, request: Request, session: SessionDep, ip: ClientIpDep
) -> JSONResponse:
    """MP4 clip from a connector camera, stored through ``services/storage.py``.

    Same order as frames: headers, flag, signature over the claimed digest and declared size
    are checked before any body byte is read, the body is then read under a streaming cap and
    its digest must equal the signed one.
    """
    await _limit(request, f"connector-clip:{ip or 'unknown'}", CLIP_LIMIT)
    headers = request.headers
    connector_id = headers.get(proto.FRAME_HEADER_CONNECTOR, "")
    signature = headers.get(proto.FRAME_HEADER_SIGNATURE, "")
    try:
        ts = int(headers.get(proto.FRAME_HEADER_TS, ""))
    except ValueError:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid request") from None
    await _gate(request, session, connector_id, CLIPS_FLAG)
    found = await svc.frame_auth(session, connector_id, source_id)
    if found is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid request")
    connector, source, key = found
    digest = headers.get(proto.FRAME_HEADER_SHA256, "").lower()
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid request")
    event_id = headers.get(proto.CLIP_HEADER_EVENT) or None
    if event_id is not None and len(event_id) > 64:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid request")
    if (
        proto.verify_clip_header(
            key,
            connector_id=connector.id,
            source_id=source_id,
            ts=ts,
            signature=signature,
            sha256=digest,
            event_id=event_id,
        )
        is not None
    ):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid request")
    declared = headers.get("content-length", "")
    if not declared.isdigit():
        raise HTTPException(status.HTTP_411_LENGTH_REQUIRED, "Length required")
    if int(declared) > proto.MAX_CLIP_BYTES:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "Clip too large")
    body = await _read_capped(request, proto.MAX_CLIP_BYTES)
    if body is None:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "Clip too large")
    if not hmac.compare_digest(hashlib.sha256(body).hexdigest(), digest):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid request")
    try:
        fresh = await request.app.state.bus.client.set(
            f"vp:connector-clip:{signature}", 1, nx=True, ex=proto.MAX_SKEW_SECONDS * 2
        )
    except Exception:  # noqa: BLE001 - any store failure must not let a replay through
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Try again") from None
    if not fresh:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid request")
    if body[4:8] != b"ftyp":
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "Not an MP4")
    if event_id is not None:
        # The signature proves the connector named this event; the event must also be one of
        # this camera's own, so a connector can never attach footage across tenants or cameras.
        linked = (
            await session.execute(
                sa.select(Event.id).where(
                    Event.id == event_id,
                    Event.org_id == source.org_id,
                    Event.source_id == source.id,
                )
            )
        ).scalar_one_or_none()
        if linked is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown event")
    clip_key = StorageKeys.connector_clip(source.org_id, source.id, ts * 1000, digest)
    await request.app.state.storage.put_bytes(clip_key, body, "video/mp4")
    days = await compliance.media_days_for(session, source.org_id, source.id)
    session.add(
        ConnectorClip(
            org_id=source.org_id,
            source_id=source.id,
            connector_id=connector.id,
            event_id=event_id,
            storage_key=clip_key,
            sha256=digest,
            size_bytes=len(body),
            expires_at=datetime.now(UTC) + timedelta(days=days),
        )
    )
    await audit.record(
        session,
        action="connector.clip_uploaded",
        target_type="camera_source",
        target_id=source.id,
        org_id=source.org_id,
        metadata={
            "connector_id": connector.id,
            "bytes": len(body),
            "key": clip_key,
            "event_id": event_id,
        },
    )
    await session.commit()
    return JSONResponse({"accepted": True, "key": clip_key}, status_code=202)
