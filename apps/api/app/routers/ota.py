"""Firmware releases and over-the-air offers.

Three surfaces:

- ``/admin/firmware-releases``: platform staff create (and sign), halt, resume and roll back
  releases. Releases are shared by every organisation.
- ``/devices/{id}/ota`` and ``/devices/{id}/ota-pin``: an admin of the device's own organisation
  previews what the device would be offered and pins it to a release.
- ``/devices/ota-check``: the device asks what to run. The request is signed with the device's
  HMAC key. Only a manifest and its signature come back, and the device verifies both itself.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import Field
from visionpilot_core import ota as ota_core
from visionpilot_core.schema import CamelModel

from ..deps import (
    AdminDep,
    ClientIpDep,
    CurrentUserDep,
    PlatformAdminDep,
    SessionDep,
    require_flag,
    require_member,
    require_platform_admin,
    require_public_flag,
)
from ..models import Device, FirmwareRelease
from ..pagination import Page, paginate
from ..schemas import OkResponse
from ..services import audit, devices
from ..services import ota as svc
from .devices import FLAG as DEVICES_FLAG

FLAG = svc.FLAG_OTA

LimitQ = Annotated[int | None, Query(ge=1, le=200)]
CursorQ = Annotated[str | None, Query()]

admin_router = APIRouter(
    prefix="/admin/firmware-releases",
    tags=["admin-firmware"],
    dependencies=[Depends(require_platform_admin), Depends(require_flag(FLAG))],
)
device_router = APIRouter(
    prefix="/devices",
    tags=["devices"],
    dependencies=[
        Depends(require_member),
        Depends(require_flag(DEVICES_FLAG)),
        Depends(require_flag(FLAG)),
    ],
)
#: No signed-in user: the device authenticates with its signature.
check_router = APIRouter(
    prefix="/devices", tags=["devices"], dependencies=[Depends(require_public_flag(FLAG))]
)


class ReleaseIn(CamelModel):
    version_code: Annotated[int, Field(ge=1, le=0xFFFFFFFF)]
    version: Annotated[str, Field(min_length=1, max_length=40)]
    size: Annotated[int, Field(ge=1, le=0xFFFFFFFF)]
    sha256: Annotated[str, Field(pattern=r"^[0-9a-fA-F]{64}$")]
    rollback_counter: Annotated[int, Field(ge=0, le=0xFFFFFFFF)] = 0
    min_version_code: Annotated[int, Field(ge=0, le=0xFFFFFFFF)] = 0
    rollout_pct: Annotated[int, Field(ge=0, le=100)] = 100
    image_url: Annotated[str | None, Field(max_length=500, pattern=r"^https://")] = None


class ReleaseOut(CamelModel):
    id: str
    version_code: int
    version: str
    size: int
    sha256: str
    rollback_counter: int
    min_version_code: int
    rollout_pct: int
    key_id: str
    status: str
    image_url: str | None
    rollback_of_id: str | None
    created_at: datetime


class ManifestOut(CamelModel):
    """What a device receives: the signed text and its signature, verified on the device."""

    manifest: str
    signature: str
    image_url: str | None


class OtaPreviewOut(CamelModel):
    decision: str
    release: ReleaseOut | None = None
    pinned_release_id: str | None = None


class PinIn(CamelModel):
    release_id: Annotated[str | None, Field(max_length=32)] = None


class OtaCheckOut(CamelModel):
    decision: str
    offer: ManifestOut | None = None


def _out(row: FirmwareRelease) -> ReleaseOut:
    return ReleaseOut(
        id=row.id,
        version_code=row.version_code,
        version=row.version,
        size=row.size,
        sha256=row.sha256,
        rollback_counter=row.rollback_counter,
        min_version_code=row.min_version_code,
        rollout_pct=row.rollout_pct,
        key_id=row.key_id,
        status=row.status,
        image_url=row.image_url,
        rollback_of_id=row.rollback_of_id,
        created_at=row.created_at,
    )


def _manifest(row: FirmwareRelease) -> ManifestOut:
    return ManifestOut(manifest=row.manifest_text, signature=row.signature, image_url=row.image_url)


async def _release(session: SessionDep, release_id: str) -> FirmwareRelease:
    row = await session.get(FirmwareRelease, release_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Release not found")
    return row


# ------------------------------------------------------------------ platform staff


@admin_router.get("", response_model=Page[ReleaseOut])
async def list_releases(
    session: SessionDep,
    release_status: Annotated[
        str | None, Query(alias="status", pattern="^(active|halted)$")
    ] = None,
    limit: LimitQ = None,
    cursor: CursorQ = None,
) -> Page[ReleaseOut]:
    query = sa.select(FirmwareRelease)
    if release_status:
        query = query.where(FirmwareRelease.status == release_status)
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=FirmwareRelease.created_at,
        id_col=FirmwareRelease.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={"status": release_status},
    )
    return Page[ReleaseOut](items=[_out(r[0]) for r in rows], next_cursor=next_cursor)


@admin_router.post("", response_model=ReleaseOut, status_code=status.HTTP_201_CREATED)
async def create_release(
    body: ReleaseIn, session: SessionDep, admin: PlatformAdminDep, ip: ClientIpDep
) -> ReleaseOut:
    try:
        row = await svc.create_release(
            session,
            version_code=body.version_code,
            version=body.version,
            size=body.size,
            sha256=body.sha256,
            rollback_counter=body.rollback_counter,
            min_version_code=body.min_version_code,
            rollout_pct=body.rollout_pct,
            image_url=body.image_url,
            actor_id=admin.id,
        )
    except svc.OtaError as exc:
        await session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    await session.commit()
    return _out(row)


@admin_router.post("/{release_id}/halt", response_model=OkResponse)
async def halt_release(release_id: str, session: SessionDep, admin: PlatformAdminDep) -> OkResponse:
    row = await _release(session, release_id)
    await svc.set_status(session, row, svc.STATUS_HALTED, actor_id=admin.id)
    await session.commit()
    return OkResponse()


@admin_router.post("/{release_id}/resume", response_model=OkResponse)
async def resume_release(
    release_id: str, session: SessionDep, admin: PlatformAdminDep
) -> OkResponse:
    row = await _release(session, release_id)
    await svc.set_status(session, row, svc.STATUS_ACTIVE, actor_id=admin.id)
    await session.commit()
    return OkResponse()


@admin_router.post("/{release_id}/rollback", response_model=ReleaseOut, status_code=201)
async def rollback_release(
    release_id: str, session: SessionDep, admin: PlatformAdminDep
) -> ReleaseOut:
    """Re-ship this release's image as a new, higher release and halt every newer release."""
    source = await _release(session, release_id)
    try:
        row = await svc.rollback_to(session, source, actor_id=admin.id)
    except svc.OtaError as exc:
        await session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    await session.commit()
    return _out(row)


# ------------------------------------------------------------------ organisation admins


async def _device(session: SessionDep, org_id: str, device_id: str) -> Device:
    device = await devices.load_device(session, org_id, device_id)
    if device is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Device not found")
    return device


@device_router.get("/{device_id}/ota", response_model=OtaPreviewOut)
async def preview_offer(
    device_id: str, request: Request, session: SessionDep, user: CurrentUserDep
) -> OtaPreviewOut:
    """What this device would be offered now. Uses its last reported firmware version."""
    device = await _device(session, user.org_id, device_id)
    current = _version_code_of(device)
    offer = await svc.offer_for(session, request.app.state.flags, device, current)
    return OtaPreviewOut(
        decision=offer.decision,
        release=_out(offer.release) if offer.release else None,
        pinned_release_id=device.ota_pinned_release_id,
    )


@device_router.put("/{device_id}/ota-pin", response_model=OtaPreviewOut)
async def pin_release(
    device_id: str,
    body: PinIn,
    request: Request,
    session: SessionDep,
    user: AdminDep,
    ip: ClientIpDep,
) -> OtaPreviewOut:
    device = await _device(session, user.org_id, device_id)
    try:
        await svc.pin_device(session, device, body.release_id, actor_id=user.id)
    except svc.OtaError as exc:
        await session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    await session.commit()
    offer = await svc.offer_for(session, request.app.state.flags, device, _version_code_of(device))
    return OtaPreviewOut(
        decision=offer.decision,
        release=_out(offer.release) if offer.release else None,
        pinned_release_id=device.ota_pinned_release_id,
    )


def _version_code_of(device: Device) -> int:
    """Firmware reports ``major.minor.patch``; the build number the manifest uses is
    ``major * 10000 + minor * 100 + patch``. Unknown or odd strings count as 0 (offer anything),
    and so does a minor or patch above 99, which would collide with the next field."""
    parts = (device.firmware_version or "").split(".")
    try:
        major, minor, patch = (int(p) for p in parts[:3])
    except ValueError:
        return 0
    if len(parts) != 3 or not (0 <= minor <= 99 and 0 <= patch <= 99 and major >= 0):
        return 0
    return major * 10_000 + minor * 100 + patch


# ------------------------------------------------------------------ the device


@check_router.post("/ota-check", response_model=OtaCheckOut)
async def ota_check(body: ota_core.OtaCheck, request: Request, session: SessionDep) -> OtaCheckOut:
    """Signed by the device. One answer for unknown device, bad signature and stale time."""
    device = (
        await session.execute(sa.select(Device).where(Device.id == body.device_id))
    ).scalar_one_or_none()
    if device is None or not svc.verify_check(device, body):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    offer = await svc.offer_for(session, request.app.state.flags, device, body.version_code)
    if offer.decision == "offer":
        # Only offers are audited: a device polling "up to date" would flood the log.
        await audit.record(
            session,
            action="device.ota_offered",
            target_type="device",
            target_id=device.id,
            org_id=device.org_id,
            metadata={
                "release_id": offer.release.id if offer.release else None,
                "version_code": body.version_code,
            },
        )
        await session.commit()
    return OtaCheckOut(
        decision=offer.decision, offer=_manifest(offer.release) if offer.release else None
    )


__all__ = ["admin_router", "check_router", "device_router"]
