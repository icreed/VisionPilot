"""Device registry, provisioning, commands and state history.

Everything is behind the ``feature.devices`` flag and answers 404 while it is off. Reads need
MEMBER, writes need ADMIN. Every query carries ``org_id``, so another organisation's device id
is indistinguishable from one that does not exist.
"""

from __future__ import annotations

import secrets
from typing import Annotated
from urllib.parse import urlsplit

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession
from visionpilot_core.crypto import encrypt_secret
from visionpilot_core.devices import topics
from visionpilot_core.enums import CommandStatus, DeviceKind, DeviceStatus, DeviceTransport

from ..config import get_settings
from ..deps import (
    AdminDep,
    ClientIpDep,
    CurrentUser,
    CurrentUserDep,
    SessionDep,
    require_flag,
    require_member,
)
from ..models import Device, DeviceCommand, DeviceStateLog, Organization
from ..pagination import Page, paginate
from ..schemas import (
    DeviceClaimRequest,
    DeviceCommandOut,
    DeviceCommandRequest,
    DeviceCreate,
    DeviceKeyRotateIn,
    DeviceKeyRotateOut,
    DeviceKeyStatusOut,
    DeviceOut,
    DeviceProvisionOut,
    DeviceStateOut,
    DeviceTestOut,
    DeviceUpdate,
    OkResponse,
)
from ..services import audit, devices
from ..services import connectors as connector_svc
from ..services.flags import EvalContext
from ..services.netguard import UnsafeUrl, resolve_public_url

FLAG = "feature.devices"
CERT_FLAG = "feature.device_client_certs"
KEY_PUSH_FLAG = "feature.device_key_push"
ED25519_FLAG = devices.FLAG_ED25519

router = APIRouter(
    prefix="/devices",
    tags=["devices"],
    dependencies=[Depends(require_member), Depends(require_flag(FLAG))],
)

#: Unauthenticated, rate limited, and only useful with a one-time token.
claim_router = APIRouter(prefix="/devices", tags=["devices"])

OWN_NOTICE = (
    "Low voltage dry contact only (for example 30 V DC, 1 A). Use an external relay or "
    "transistor for larger loads, and a certified smart plug for mains. Not for life-safety."
)
THIRD_PARTY_NOTICE = (
    "Third-party device: lower trust, no signed acknowledgement. Mains loads must use a "
    "certified plug. Not for life-safety."
)


def _public_address(device: Device) -> str:
    if device.kind is DeviceKind.RELAY:
        return device.address
    parts = urlsplit(device.address)
    return f"{parts.scheme}://{parts.netloc}{parts.path}"


def _device_out(device: Device) -> DeviceOut:
    third_party = device.kind.is_third_party
    return DeviceOut(
        id=device.id,
        name=device.name,
        kind=device.kind,
        status=device.status,
        connector_id=device.connector_id,
        trust_tier="third_party" if third_party else "own",
        address=_public_address(device),
        fail_safe_state=device.fail_safe_state,
        fail_safe_configured=device.fail_safe_configured,
        max_on_seconds=device.max_on_seconds,
        requires_confirmation=device.requires_confirmation,
        firmware_version=device.firmware_version,
        has_credentials=bool(device.signing_key_encrypted or device.secret_encrypted),
        last_seen_at=device.last_seen_at,
        last_state_on=device.last_state_on,
        last_power_w=device.last_power_w,
        last_state_at=device.last_state_at,
        created_at=device.created_at,
        notice=THIRD_PARTY_NOTICE if third_party else OWN_NOTICE,
    )


def _command_out(command: DeviceCommand) -> DeviceCommandOut:
    return DeviceCommandOut(
        id=command.id,
        command_id=command.command_id,
        device_id=command.device_id,
        desired_state=command.desired_state,
        duration_s=command.duration_s,
        status=command.status,
        attempts=command.attempts,
        expires_at=command.expires_at,
        event_id=command.event_id,
        acked_at=command.acked_at,
        error=command.error,
        created_at=command.created_at,
    )


async def _load_owned(session: SessionDep, user: CurrentUserDep, device_id: str) -> Device:
    device = await devices.load_device(session, user.org_id, device_id)
    if device is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Device not found")
    return device


def _broker_url() -> str:
    settings = get_settings()
    return settings.MQTT_PUBLIC_URL or settings.MQTT_URL


async def _flag_enabled(
    request: Request, session: SessionDep, user: CurrentUserDep, key: str
) -> bool:
    plan = (await session.execute(select_plan(user.org_id))).scalar_one_or_none()
    ctx = EvalContext(user_id=user.id, org_id=user.org_id, plan=plan)
    return bool(await request.app.state.flags.is_enabled(session, key, ctx))


def select_plan(org_id: str) -> sa.Select:
    return sa.select(Organization.plan).where(Organization.id == org_id)


def _bad_request(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)


# ---------------------------------------------------------------- registry


@router.get("", response_model=Page[DeviceOut])
async def list_devices(
    session: SessionDep,
    user: CurrentUserDep,
    limit: Annotated[int | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
    device_status: Annotated[DeviceStatus | None, Query(alias="status")] = None,
    kind: Annotated[DeviceKind | None, Query()] = None,
) -> Page[DeviceOut]:
    query = sa.select(Device).where(Device.org_id == user.org_id)
    if device_status is not None:
        query = query.where(Device.status == device_status)
    if kind is not None:
        query = query.where(Device.kind == kind)
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=Device.created_at,
        id_col=Device.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={
            "org": user.org_id,
            "status": device_status.value if device_status else None,
            "kind": kind.value if kind else None,
        },
    )
    return Page[DeviceOut](items=[_device_out(r[0]) for r in rows], next_cursor=next_cursor)


async def _nudge_broker(request: Request) -> None:
    """Ask the broker sync to rewrite and reload the broker files. No-op when sync is off.

    Also tells the replica that holds the sync lease, which may not be this one.
    """
    sync = getattr(request.app.state, "broker_sync", None)
    if sync is not None:
        await sync.announce()


def _check_confirmation_opt_out(requires_confirmation: bool, acknowledged: bool) -> None:
    """Physical outputs such as sirens ask a human first. Turning that off is explicit."""
    if not requires_confirmation and not acknowledged:
        raise _bad_request(
            "Turning off requiresConfirmation lets this device act without a human check. "
            "Set acknowledgeConfirmationOptOut to true to confirm."
        )


async def _audit_opt_out(
    session: AsyncSession, device: Device, user: CurrentUser, ip: str | None
) -> None:
    await audit.record(
        session,
        action="device.confirmation_opted_out",
        target_type="device",
        target_id=device.id,
        org_id=user.org_id,
        actor_id=user.id,
        metadata={"kind": device.kind.value},
        ip=ip,
    )


@router.post("", response_model=DeviceOut, status_code=status.HTTP_201_CREATED)
async def create_device(
    body: DeviceCreate, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> DeviceOut:
    _check_confirmation_opt_out(body.requires_confirmation, body.acknowledge_confirmation_opt_out)
    device = Device(
        org_id=user.org_id,
        name=body.name,
        kind=body.kind,
        transport=DeviceTransport.MQTT if body.kind is DeviceKind.RELAY else DeviceTransport.HTTP,
        status=DeviceStatus.UNPROVISIONED,
        address="",
        config={},
        fail_safe_state=bool(body.fail_safe_state),
        fail_safe_configured=body.fail_safe_state is not None,
        max_on_seconds=body.max_on_seconds,
        requires_confirmation=body.requires_confirmation,
    )

    if body.connector_id is not None and body.kind is not DeviceKind.RELAY:
        raise _bad_request("Only own relay devices can use an on-site connector")
    if body.kind is DeviceKind.RELAY:
        if body.address or body.secret:
            raise _bad_request("Own relay devices take no address or secret")
        device.config = {}
        if body.connector_id is not None:
            if not await connector_svc.usable_connector(session, user.org_id, body.connector_id):
                raise _bad_request("Connector not found")
            device.connector_id = body.connector_id
    else:
        if not body.address:
            raise _bad_request("address is required for third-party devices")
        if not body.confirm_target:
            raise _bad_request(
                "Confirm what this device controls (confirmTarget) before registering a "
                "third-party device"
            )
        try:
            devices.validate_adapter_registration(body.kind, body.address, body.config)
            adapter = devices.get_adapter(body.kind)
            sample = adapter.build_request(body.address, body.config, None, True, 30)  # type: ignore[union-attr]
            # The same guard that runs on every send. Catching a private or metadata address
            # here gives the installer an immediate, readable error.
            await resolve_public_url(sample.url)
        except devices.DeviceError as exc:
            raise _bad_request(str(exc)) from exc
        except UnsafeUrl as exc:
            raise _bad_request(f"Address not allowed: {exc}") from exc
        device.address = body.address
        device.config = dict(body.config)
        device.secret_encrypted = encrypt_secret(body.secret) if body.secret else None
        # No heartbeat exists for plain HTTP devices. They count as reachable until a
        # command says otherwise.
        device.status = DeviceStatus.ONLINE

    session.add(device)
    await session.flush()
    if body.kind is DeviceKind.RELAY:
        device.address = topics.cmd_topic(device.org_id, device.id)

    await audit.record(
        session,
        action="device.created",
        target_type="device",
        target_id=device.id,
        org_id=user.org_id,
        actor_id=user.id,
        metadata={"kind": body.kind.value, "failSafeConfigured": device.fail_safe_configured},
        ip=ip,
    )
    if not body.requires_confirmation:
        await _audit_opt_out(session, device, user, ip)
    await session.commit()
    return _device_out(device)


@router.get("/{device_id}", response_model=DeviceOut)
async def get_device(device_id: str, session: SessionDep, user: CurrentUserDep) -> DeviceOut:
    return _device_out(await _load_owned(session, user, device_id))


@router.patch("/{device_id}", response_model=DeviceOut)
async def update_device(
    device_id: str,
    body: DeviceUpdate,
    session: SessionDep,
    user: AdminDep,
    ip: ClientIpDep,
) -> DeviceOut:
    device = await _load_owned(session, user, device_id)
    if device.status is DeviceStatus.REVOKED:
        raise _bad_request("Device is revoked")
    changed: list[str] = []
    if body.name is not None:
        device.name = body.name
        changed.append("name")
    if "fail_safe_state" in body.model_fields_set and body.fail_safe_state is not None:
        device.fail_safe_state = body.fail_safe_state
        device.fail_safe_configured = True
        changed.append("failSafeState")
    if body.max_on_seconds is not None:
        device.max_on_seconds = body.max_on_seconds
        changed.append("maxOnSeconds")
    if body.requires_confirmation is not None:
        _check_confirmation_opt_out(
            body.requires_confirmation, body.acknowledge_confirmation_opt_out
        )
        if device.requires_confirmation and not body.requires_confirmation:
            await _audit_opt_out(session, device, user, ip)
        device.requires_confirmation = body.requires_confirmation
        changed.append("requiresConfirmation")
    await audit.record(
        session,
        action="device.updated",
        target_type="device",
        target_id=device.id,
        org_id=user.org_id,
        actor_id=user.id,
        metadata={"changed": changed},
        ip=ip,
    )
    await session.commit()
    return _device_out(device)


# ---------------------------------------------------------------- credentials


@router.post("/{device_id}/provision", response_model=DeviceProvisionOut)
async def provision_device(
    device_id: str, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> DeviceProvisionOut:
    """Issue a one-time claim token. It is shown here once and expires."""
    device = await _load_owned(session, user, device_id)
    try:
        token, expires = await devices.start_provisioning(
            session, device, ttl_seconds=get_settings().DEVICE_PROVISIONING_TTL_SECONDS
        )
    except devices.DeviceError as exc:
        raise _bad_request(str(exc)) from exc
    await audit.record(
        session,
        action="device.provisioning_started",
        target_type="device",
        target_id=device.id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
    )
    await session.commit()
    return DeviceProvisionOut(token=token, expires_at=expires)


@claim_router.post("/claim")
async def claim_device(
    body: DeviceClaimRequest, request: Request, session: SessionDep
) -> dict[str, object]:
    """Exchange the one-time token for broker credentials and the signing key, once."""

    async def _flag_on(device: Device) -> bool:
        plan = (
            await session.execute(
                sa.select(Organization.plan).where(Organization.id == device.org_id)
            )
        ).scalar_one_or_none()
        ctx = EvalContext(org_id=device.org_id, plan=plan)
        return await request.app.state.flags.is_enabled(session, FLAG, ctx)

    async def _ed25519_on(device: Device) -> bool:
        plan = (
            await session.execute(
                sa.select(Organization.plan).where(Organization.id == device.org_id)
            )
        ).scalar_one_or_none()
        ctx = EvalContext(org_id=device.org_id, plan=plan)
        return await request.app.state.flags.is_enabled(session, ED25519_FLAG, ctx)

    credentials = await devices.claim_device(
        session, body.token, broker_url=_broker_url(), allowed=_flag_on, ed25519=_ed25519_on
    )
    if credentials is None:
        # One answer for unknown, used, expired and revoked.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invalid token")
    await session.commit()
    await _nudge_broker(request)
    return credentials.as_dict()


@router.post("/{device_id}/rotate-credentials")
async def rotate_credentials(
    device_id: str, request: Request, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> dict[str, object]:
    device = await _load_owned(session, user, device_id)
    try:
        credentials = await devices.rotate_credentials(
            session,
            device,
            broker_url=_broker_url(),
            ed25519=await _flag_enabled(request, session, user, ED25519_FLAG),
        )
    except devices.DeviceError as exc:
        raise _bad_request(str(exc)) from exc
    await audit.record(
        session,
        action="device.credentials_rotated",
        target_type="device",
        target_id=device.id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
    )
    await session.commit()
    await _nudge_broker(request)
    return credentials.as_dict()


@router.post("/{device_id}/rotate-key", dependencies=[Depends(require_flag(KEY_PUSH_FLAG))])
async def rotate_key(
    device_id: str,
    body: DeviceKeyRotateIn,
    request: Request,
    session: SessionDep,
    user: AdminDep,
    ip: ClientIpDep,
) -> DeviceKeyRotateOut:
    """Push a new key to the device over the signed command channel.

    Nothing secret is returned: the device receives the key in a signed ``key.rotate`` command
    (a new HMAC key arrives sealed under the one it holds). The old key keeps working until the
    device confirms the new one, and then overlaps for 24 hours.
    """
    if body.kind == "ed25519" and not await _flag_enabled(request, session, user, ED25519_FLAG):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    device = await _load_owned(session, user, device_id)
    try:
        started = await request.app.state.devices.start_key_rotation(
            session, device, kind=body.kind, actor_id=user.id
        )
    except devices.DeviceError as exc:
        await session.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return DeviceKeyRotateOut(command_id=started.command_id, kind=started.kind, kid=started.kid)


@router.get("/{device_id}/keys", response_model=DeviceKeyStatusOut)
async def key_status(
    device_id: str, session: SessionDep, user: CurrentUserDep
) -> DeviceKeyStatusOut:
    """Which keys the device is on. Key ids and states only, never key material."""
    device = await _load_owned(session, user, device_id)
    return DeviceKeyStatusOut(
        command_alg=device.command_alg,
        command_key_id=device.command_key_id,
        retired_command_key_ids=list(device.retired_command_key_ids),
        signing_key_id=device.signing_key_id,
        key_version=device.key_version,
        rotation_pending=device.pending_rotation_command_id is not None,
        pending_signing_key_id=device.pending_signing_key_id,
        pending_command_key_id=device.pending_command_key_id,
        previous_signing_key_id=device.previous_signing_key_id,
        previous_key_expires_at=device.previous_key_expires_at,
    )


@router.post("/{device_id}/issue-certificate", dependencies=[Depends(require_flag(CERT_FLAG))])
async def issue_certificate(
    device_id: str, request: Request, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> dict[str, object]:
    """Issue a client certificate for the device. The private key is returned once.

    Replaces any password or earlier certificate, which is revoked (CRL and live disconnect).
    """
    issuer = getattr(request.app.state, "cert_issuer", None)
    if issuer is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Device certificate issuing is not configured",
        )
    device = await _load_owned(session, user, device_id)
    try:
        issued = await devices.issue_certificate(session, device, issuer, broker_url=_broker_url())
    except devices.DeviceError as exc:
        raise _bad_request(str(exc)) from exc
    await audit.record(
        session,
        action="device.certificate_issued",
        target_type="device",
        target_id=device.id,
        org_id=user.org_id,
        actor_id=user.id,
        metadata={
            "fingerprint": issued.certificate.fingerprint,
            "serial": issued.certificate.serial,
        },
        ip=ip,
    )
    await session.commit()
    await _nudge_broker(request)
    return issued.as_dict()


@router.post("/{device_id}/revoke", response_model=OkResponse)
async def revoke_device(
    device_id: str, request: Request, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> OkResponse:
    device = await _load_owned(session, user, device_id)
    failed = await devices.revoke_device(session, device)
    await audit.record(
        session,
        action="device.revoked",
        target_type="device",
        target_id=device.id,
        org_id=user.org_id,
        actor_id=user.id,
        metadata={"failedCommands": len(failed)},
        ip=ip,
    )
    await session.commit()
    await _nudge_broker(request)
    return OkResponse()


# ---------------------------------------------------------------- commands and history


@router.post("/{device_id}/test", response_model=DeviceTestOut)
async def test_command(
    device_id: str,
    body: DeviceCommandRequest,
    request: Request,
    session: SessionDep,
    user: AdminDep,
    ip: ClientIpDep,
) -> DeviceTestOut:
    """Send a manual command and report what the device did. Audited."""
    device = await _load_owned(session, user, device_id)
    service = getattr(request.app.state, "devices", None)
    if service is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Device service unavailable"
        )
    command_id = "man_" + secrets.token_hex(14)
    outcome = await service.dispatch(
        org_id=user.org_id,
        device_id=device.id,
        state=body.state,
        duration_s=body.duration_seconds,
        command_id=command_id,
        event_id=None,
        actor_id=user.id,
    )
    command = (
        await session.execute(
            sa.select(DeviceCommand).where(DeviceCommand.command_id == command_id)
        )
    ).scalar_one_or_none()
    await audit.record(
        session,
        action="device.test_command",
        target_type="device",
        target_id=device.id,
        org_id=user.org_id,
        actor_id=user.id,
        metadata={
            "state": body.state,
            "durationSeconds": body.duration_seconds,
            "commandId": command_id,
            "ok": outcome.ok,
            "error": outcome.error,
        },
        ip=ip,
    )
    await session.commit()
    return DeviceTestOut(
        ok=outcome.ok,
        error=outcome.error,
        command=_command_out(command) if command is not None else None,
    )


@router.get("/{device_id}/commands", response_model=Page[DeviceCommandOut])
async def list_commands(
    device_id: str,
    session: SessionDep,
    user: CurrentUserDep,
    limit: Annotated[int | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
    command_status: Annotated[CommandStatus | None, Query(alias="status")] = None,
) -> Page[DeviceCommandOut]:
    await _load_owned(session, user, device_id)
    query = sa.select(DeviceCommand).where(
        DeviceCommand.device_id == device_id, DeviceCommand.org_id == user.org_id
    )
    if command_status is not None:
        query = query.where(DeviceCommand.status == command_status)
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=DeviceCommand.created_at,
        id_col=DeviceCommand.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={
            "device": device_id,
            "status": command_status.value if command_status else None,
        },
    )
    return Page[DeviceCommandOut](items=[_command_out(r[0]) for r in rows], next_cursor=next_cursor)


@router.get("/{device_id}/states", response_model=Page[DeviceStateOut])
async def list_states(
    device_id: str,
    session: SessionDep,
    user: CurrentUserDep,
    limit: Annotated[int | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[DeviceStateOut]:
    await _load_owned(session, user, device_id)
    rows, next_cursor = await paginate(
        session,
        sa.select(DeviceStateLog).where(
            DeviceStateLog.device_id == device_id, DeviceStateLog.org_id == user.org_id
        ),
        sort_col=DeviceStateLog.at,
        id_col=DeviceStateLog.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].at, r[0].id),
        filters={"device": device_id},
    )
    return Page[DeviceStateOut](
        items=[
            DeviceStateOut(
                id=r[0].id,
                reported_state=r[0].reported_state,
                online=r[0].online,
                power_w=r[0].power_w,
                at=r[0].at,
            )
            for r in rows
        ],
        next_cursor=next_cursor,
    )
