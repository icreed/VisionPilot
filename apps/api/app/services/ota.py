"""Signed firmware releases, staged rollout, per-device pins and rollback.

A release is a manifest (version, size, image hash, anti-rollback counter, minimum version,
rollout share) that the platform signs with its Ed25519 OTA key. The device verifies the exact
text, then decides for itself (``visionpilot_core.ota.evaluate_ota``, mirrored in firmware).
The cloud only decides what to *offer*.

- ``kill.ota`` and ``feature.ota`` are both needed. The kill switch is read uncached, so an
  emergency stop applies on every replica at once. When either is off, no manifest is offered.
- Versions only go up. A release must have a higher ``version_code`` than every earlier one and
  must not lower the anti-rollback counter. A rollback is therefore a *new* release that
  re-ships an older image, never a lower number.
- A device may be pinned to one release by an admin of its own organisation. The pin skips the
  staged rollout share, not the signature or the device-side checks.
- Releases are platform data, shared by all organisations. Pins live on the device row, which is
  organisation scoped, so one organisation cannot see or change another's devices.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from visionpilot_core import ota
from visionpilot_core.devices import command_keys as ck
from visionpilot_core.devices import protocol

from ..config import get_settings
from ..models import Device, FirmwareRelease
from . import audit
from . import devices as device_svc
from .flags import EvalContext, FlagService

FLAG_OTA = "feature.ota"
FLAG_OTA_KILL = "kill.ota"

STATUS_ACTIVE = "active"
STATUS_HALTED = "halted"


class OtaError(Exception):
    """A release or pin operation was refused. The message is safe to show to the caller."""


def signing_seed() -> bytes:
    key = get_settings().OTA_SIGNING_KEY
    if not key:
        raise OtaError("Firmware signing is not configured")
    return bytes.fromhex(key)


def public_key() -> bytes:
    return ck.public_from_seed(signing_seed())


async def ota_allowed(flags: FlagService, session: AsyncSession, org_id: str | None) -> bool:
    ctx = EvalContext(org_id=org_id)
    return await flags.is_enabled_uncached(session, FLAG_OTA_KILL, ctx) and await flags.is_enabled(
        session, FLAG_OTA, ctx
    )


async def _latest(session: AsyncSession) -> FirmwareRelease | None:
    return (
        await session.execute(
            sa.select(FirmwareRelease).order_by(FirmwareRelease.version_code.desc()).limit(1)
        )
    ).scalar_one_or_none()


async def create_release(
    session: AsyncSession,
    *,
    version_code: int,
    version: str,
    size: int,
    sha256: str,
    rollback_counter: int,
    min_version_code: int,
    rollout_pct: int,
    image_url: str | None,
    actor_id: str | None,
    rollback_of_id: str | None = None,
) -> FirmwareRelease:
    seed = signing_seed()
    latest = await _latest(session)
    if latest is not None:
        if version_code <= latest.version_code:
            raise OtaError("version_code must be higher than every earlier release")
        if rollback_counter < latest.rollback_counter:
            raise OtaError("rollback_counter cannot be lower than the latest release")
    manifest = ota.OtaManifest(
        version_code=version_code,
        size=size,
        sha256=sha256.lower(),
        kid=get_settings().OTA_KEY_ID,
        min_version_code=min_version_code or None,
        rollback_counter=rollback_counter,
        rollout_pct=rollout_pct,
    )
    text, signature = ota.sign_manifest(seed, manifest)
    row = FirmwareRelease(
        version_code=version_code,
        version=version,
        size=size,
        sha256=manifest.sha256,
        rollback_counter=rollback_counter,
        min_version_code=min_version_code,
        rollout_pct=rollout_pct,
        key_id=get_settings().OTA_KEY_ID,
        manifest_text=text,
        signature=signature,
        image_url=image_url,
        status=STATUS_ACTIVE,
        rollback_of_id=rollback_of_id,
        created_by_id=actor_id,
    )
    session.add(row)
    await session.flush()
    await audit.record(
        session,
        action="firmware.release_created",
        target_type="firmware_release",
        target_id=row.id,
        actor_id=actor_id,
        metadata={
            "version_code": version_code,
            "rollout_pct": rollout_pct,
            "rollback_of": rollback_of_id,
        },
    )
    return row


async def rollback_to(
    session: AsyncSession, source: FirmwareRelease, *, actor_id: str | None
) -> FirmwareRelease:
    """Ship ``source``'s image again as a new, higher release, and halt every newer release.

    Devices refuse lower version numbers, so "going back" means moving forward to the old
    image. The counter stays where it is: rolling back never re-opens a security fix.
    """
    if source.status == STATUS_HALTED:
        # Operators halt a release because its image is bad. Re-shipping it as an active 100%
        # release would bypass both the halt and the staged rollout.
        raise OtaError("Release is halted and cannot be the source of a rollback")
    latest = await _latest(session)
    assert latest is not None
    newer = (
        (
            await session.execute(
                sa.select(FirmwareRelease).where(
                    FirmwareRelease.version_code > source.version_code,
                    FirmwareRelease.status == STATUS_ACTIVE,
                )
            )
        )
        .scalars()
        .all()
    )
    for release in newer:
        release.status = STATUS_HALTED
    row = await create_release(
        session,
        version_code=latest.version_code + 1,
        version=source.version,
        size=source.size,
        sha256=source.sha256,
        rollback_counter=latest.rollback_counter,
        min_version_code=0,
        rollout_pct=100,
        image_url=source.image_url,
        actor_id=actor_id,
        rollback_of_id=source.id,
    )
    await audit.record(
        session,
        action="firmware.rolled_back",
        target_type="firmware_release",
        target_id=row.id,
        actor_id=actor_id,
        metadata={"source": source.id, "halted": [r.id for r in newer]},
    )
    return row


async def set_status(
    session: AsyncSession, release: FirmwareRelease, status: str, *, actor_id: str | None
) -> None:
    release.status = status
    await audit.record(
        session,
        action="firmware.release_halted" if status == STATUS_HALTED else "firmware.release_resumed",
        target_type="firmware_release",
        target_id=release.id,
        actor_id=actor_id,
    )


async def pin_device(
    session: AsyncSession,
    device: Device,
    release_id: str | None,
    *,
    actor_id: str | None,
) -> FirmwareRelease | None:
    """Pin a device to a release, or clear the pin. The device is already org scoped."""
    release: FirmwareRelease | None = None
    if release_id is not None:
        release = await session.get(FirmwareRelease, release_id)
        if release is None:
            raise OtaError("Release not found")
        if release.status != STATUS_ACTIVE:
            raise OtaError("Release is halted")
    device.ota_pinned_release_id = release_id
    await audit.record(
        session,
        action="device.ota_pinned" if release_id else "device.ota_unpinned",
        target_type="device",
        target_id=device.id,
        org_id=device.org_id,
        actor_id=actor_id,
        metadata={"release_id": release_id},
    )
    return release


@dataclass(frozen=True, slots=True)
class OtaOffer:
    #: ``offer``, ``halted``, ``up_to_date`` or ``not_in_rollout``.
    decision: str
    release: FirmwareRelease | None = None


async def offer_for(
    session: AsyncSession,
    flags: FlagService,
    device: Device,
    current_version_code: int,
) -> OtaOffer:
    """What to tell a device that runs ``current_version_code``."""
    if not await ota_allowed(flags, session, device.org_id):
        return OtaOffer("halted")
    release: FirmwareRelease | None = None
    pinned = False
    if device.ota_pinned_release_id:
        release = await session.get(FirmwareRelease, device.ota_pinned_release_id)
        pinned = release is not None
        if release is not None and release.status != STATUS_ACTIVE:
            release = None
    if release is None and not pinned:
        release = (
            await session.execute(
                sa.select(FirmwareRelease)
                .where(
                    FirmwareRelease.status == STATUS_ACTIVE,
                    FirmwareRelease.version_code > current_version_code,
                )
                .order_by(FirmwareRelease.version_code.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
    if release is None or release.version_code <= current_version_code:
        return OtaOffer("up_to_date")
    if release.min_version_code > current_version_code:
        return OtaOffer("up_to_date")
    if (
        not pinned
        and release.rollout_pct < 100
        and ota.rollout_bucket(device.id, release.version_code) >= release.rollout_pct
    ):
        return OtaOffer("not_in_rollout")
    return OtaOffer("offer", release)


def verify_check(device: Device, request: ota.OtaCheck, *, now: datetime | None = None) -> bool:
    """Check a device's signed ``OtaCheck``: key by id, device id, and a fresh timestamp."""
    if request.device_id != device.id or not device.signing_key_encrypted:
        return False
    keys = device_svc.hmac_key_set(device, now)
    for key in protocol.report_candidates(keys, request.kid):
        if protocol.signature_valid(key, request):
            drift = abs(request.ts - protocol.epoch(now))
            return drift <= protocol.MAX_REPORT_SKEW_SECONDS
    return False


__all__ = [
    "FLAG_OTA",
    "FLAG_OTA_KILL",
    "OtaError",
    "OtaOffer",
    "create_release",
    "offer_for",
    "ota_allowed",
    "pin_device",
    "public_key",
    "rollback_to",
    "set_status",
    "verify_check",
]
