"""Camera sources and their zones."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy.orm import selectinload
from visionpilot_core.constants import Streams
from visionpilot_core.contracts import SourceControl
from visionpilot_core.crypto import encrypt_secret, redact_stream_url
from visionpilot_core.enums import SourceKind, SourceStatus
from visionpilot_core.presets import get_preset

from ..config import get_settings
from ..deps import AdminDep, ClientIpDep, CurrentUserDep, SessionDep, require_member
from ..models import CameraSource, Organization, Trigger, Zone
from ..pagination import Page, paginate
from ..schemas import (
    OkResponse,
    SourceCreate,
    SourceDetailOut,
    SourceOut,
    SourceUpdate,
    TriggerSummaryOut,
    ZoneCreate,
    ZoneOut,
    ZoneUpdate,
)
from ..services import audit
from ..services import camera_sources as cams
from ..services import connectors as connectors_service

log = logging.getLogger(__name__)

router = APIRouter(
    prefix="/sources",
    tags=["sources"],
    dependencies=[Depends(require_member)],
)


def _zone_out(zone: Zone) -> ZoneOut:
    return ZoneOut(
        id=zone.id,
        source_id=zone.source_id,
        name=zone.name,
        color=zone.color,
        polygon=list(zone.polygon or []),
    )


STREAMING_WINDOW = timedelta(seconds=30)


def _is_streaming(source: CameraSource) -> bool:
    last = source.last_frame_at
    if last is None or source.status is not SourceStatus.ONLINE:
        return False
    if last.tzinfo is None:
        last = last.replace(tzinfo=UTC)
    return datetime.now(UTC) - last <= STREAMING_WINDOW


def _unprocessable(detail: str) -> HTTPException:
    return HTTPException(status_code=422, detail=detail)


async def _check_public_http(url: str) -> None:
    try:
        await cams.check_http_url_public(url)
    except cams.UnsafeUrl as exc:
        raise _unprocessable(f"Stream URL is not allowed: {exc}") from exc


def _source_out(source: CameraSource, trigger_count: int = 0) -> SourceOut:
    """Build the response.

    ``encrypted_url`` is never read here — the decrypted stream URL only ever travels to the
    ingest workers, through the Redis bundle.
    """
    return SourceOut(
        id=source.id,
        name=source.name,
        location=source.location,
        kind=source.kind,
        status=source.status,
        redacted_url=source.redacted_url,
        connector_id=source.connector_id,
        width=source.width,
        height=source.height,
        sample_fps=source.sample_fps,
        burst_fps=source.burst_fps,
        timezone=source.timezone,
        last_frame_at=source.last_frame_at,
        last_error_text=source.last_error_text,
        created_at=source.created_at,
        zones=[_zone_out(z) for z in source.zones],
        trigger_count=trigger_count,
        streaming=_is_streaming(source),
    )


async def _load_owned(session: SessionDep, user: CurrentUserDep, source_id: str) -> CameraSource:
    """Fetch a source scoped to the caller's org.

    The org filter is part of the query, never a check afterwards — that is what makes it
    impossible to forget on a later code path.
    """
    source = (
        await session.execute(
            sa.select(CameraSource)
            .where(CameraSource.id == source_id, CameraSource.org_id == user.org_id)
            .options(selectinload(CameraSource.zones))
        )
    ).scalar_one_or_none()
    if source is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Camera source not found")
    return source


async def _notify_ingest(request: Request, action: str, source_id: str, org_id: str) -> None:
    """Nudge the workers so a change applies without waiting for the reconcile tick.

    Failure is logged, not raised: the workers also reconcile on a timer, so a lost nudge
    delays a change rather than losing it, and it is not worth failing the user's request.
    """
    bus = getattr(request.app.state, "bus", None)
    if bus is None:
        return
    try:
        await bus.publish(
            Streams.SOURCE_CONTROL,
            SourceControl(action=action, source_id=source_id, org_id=org_id),  # type: ignore[arg-type]
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("could not notify ingest about %s on %s: %s", action, source_id, exc)


# ---------------------------------------------------------------- sources


@router.get("", response_model=Page[SourceOut])
async def list_sources(
    session: SessionDep,
    user: CurrentUserDep,
    limit: Annotated[int | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[SourceOut]:
    """Keyset paginated (default 50, max 200). Returns ``{items, nextCursor}``."""
    rows, next_cursor = await paginate(
        session,
        sa.select(CameraSource, sa.func.count(Trigger.id))
        .outerjoin(Trigger, Trigger.source_id == CameraSource.id)
        .where(CameraSource.org_id == user.org_id)
        .options(selectinload(CameraSource.zones))
        .group_by(CameraSource.id),
        sort_col=CameraSource.created_at,
        id_col=CameraSource.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={"org": user.org_id},
    )
    return Page[SourceOut](
        items=[_source_out(source, count) for source, count in rows], next_cursor=next_cursor
    )


@router.get("/{source_id}", response_model=SourceDetailOut)
async def get_source(source_id: str, session: SessionDep, user: CurrentUserDep) -> SourceDetailOut:
    source = await _load_owned(session, user, source_id)
    triggers = (
        (
            await session.execute(
                sa.select(Trigger)
                .where(Trigger.source_id == source_id)
                .order_by(Trigger.created_at.desc())
            )
        )
        .scalars()
        .all()
    )

    base = _source_out(source, len(triggers))
    return SourceDetailOut(
        **base.model_dump(by_alias=False),
        triggers=[
            TriggerSummaryOut(id=t.id, name=t.name, preset_id=t.preset_id, enabled=t.enabled)
            for t in triggers
        ],
    )


@router.post("", response_model=SourceOut, status_code=status.HTTP_201_CREATED)
async def create_source(
    body: SourceCreate,
    request: Request,
    response: Response,
    session: SessionDep,
    user: AdminDep,
    ip: ClientIpDep,
) -> SourceOut:
    """Adding a camera has cost and privacy implications, so it is not a MEMBER action."""
    org = (
        await session.execute(sa.select(Organization).where(Organization.id == user.org_id))
    ).scalar_one()

    current = (
        await session.execute(
            sa.select(sa.func.count(CameraSource.id)).where(CameraSource.org_id == user.org_id)
        )
    ).scalar_one()

    if current >= org.max_cameras:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(f"Camera limit reached ({org.max_cameras}). Contact support to raise it."),
        )

    quotas = getattr(request.app.state, "quotas", None)
    if quotas is not None:
        decision = await quotas.enforce(session, user.org_id, "cameras", add=1)
        if decision is not None and decision.state == "warn":
            response.headers["X-Quota-Warning"] = f"cameras {decision.used + 1}/{decision.limit}"

    settings = get_settings()

    needed_flag = cams.KIND_FLAGS.get(body.kind)
    if needed_flag and not await cams.flag_on(
        request.app.state.flags, session, user.org_id, user.id, needed_flag
    ):
        # Same answer a disabled feature gives everywhere else.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")

    if body.kind is SourceKind.BROWSER_CAMERA:
        if not cams.browser_camera_configured(settings):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Browser cameras are not configured on this server",
            )
        # The URL contains the source id, so it is set after the row has an id.
        stream_url = "rtsp://pending/"
        redacted = "webrtc://this-device"
    else:
        assert body.stream_url is not None  # enforced by SourceCreate
        stream_url = body.stream_url
        redacted = redact_stream_url(stream_url)
        if body.kind in cams.HTTP_KINDS:
            await _check_public_http(stream_url)

    if body.kind is SourceKind.CONNECTOR:
        assert body.connector_id is not None  # enforced by SourceCreate
        if not await connectors_service.usable_connector(session, user.org_id, body.connector_id):
            raise _unprocessable("Connector not found or revoked")

    source = CameraSource(
        org_id=user.org_id,
        name=body.name,
        location=body.location,
        kind=body.kind,
        connector_id=body.connector_id,
        status=SourceStatus.PENDING,
        encrypted_url=encrypt_secret(stream_url, settings.CREDENTIAL_ENCRYPTION_KEY),
        redacted_url=redacted,
        timezone=body.timezone,
        sample_fps=body.sample_fps,
        burst_fps=body.burst_fps,
    )
    session.add(source)
    await session.flush()
    if body.kind is SourceKind.BROWSER_CAMERA:
        source.encrypted_url = encrypt_secret(
            cams.internal_rtsp_url(source.id, settings), settings.CREDENTIAL_ENCRYPTION_KEY
        )

    await audit.record(
        session,
        action="source.created",
        target_type="camera_source",
        target_id=source.id,
        org_id=user.org_id,
        actor_id=user.id,
        # Redacted form only — an audit log must never become the place a password leaks.
        metadata={"name": body.name, "kind": body.kind.value, "url": source.redacted_url},
        ip=ip,
    )
    await session.commit()
    await session.refresh(source, ["zones"])

    await _notify_ingest(request, "UPSERT", source.id, user.org_id)
    return _source_out(source)


@router.patch("/{source_id}", response_model=SourceOut)
async def update_source(
    source_id: str,
    body: SourceUpdate,
    request: Request,
    session: SessionDep,
    user: AdminDep,
    ip: ClientIpDep,
) -> SourceOut:
    source = await _load_owned(session, user, source_id)
    changed: list[str] = []

    for field in ("name", "location", "timezone", "sample_fps", "burst_fps"):
        value = getattr(body, field)
        if value is not None:
            setattr(source, field, value)
            changed.append(field)

    if body.stream_url is not None:
        if source.kind is SourceKind.BROWSER_CAMERA:
            raise _unprocessable("A browser camera has no stream URL")
        try:
            body.stream_url = cams.check_url_syntax(source.kind, body.stream_url)
        except ValueError as exc:
            raise _unprocessable(str(exc)) from exc
        if source.kind in cams.HTTP_KINDS:
            await _check_public_http(body.stream_url)
        settings = get_settings()
        source.encrypted_url = encrypt_secret(body.stream_url, settings.CREDENTIAL_ENCRYPTION_KEY)
        source.redacted_url = redact_stream_url(body.stream_url)
        # Credentials changed, so previous failures are no longer meaningful.
        source.status = SourceStatus.PENDING
        source.failure_count = 0
        source.last_error_text = None
        changed.append("stream_url")

    if body.enabled is not None:
        source.status = SourceStatus.PENDING if body.enabled else SourceStatus.DISABLED
        changed.append("enabled")

    await audit.record(
        session,
        action="source.updated",
        target_type="camera_source",
        target_id=source.id,
        org_id=user.org_id,
        actor_id=user.id,
        metadata={"fields": changed},
        ip=ip,
    )
    await session.commit()
    await session.refresh(source, ["zones"])

    await _notify_ingest(request, "UPSERT", source.id, user.org_id)
    return _source_out(source)


@router.delete("/{source_id}", response_model=OkResponse)
async def delete_source(
    source_id: str,
    request: Request,
    session: SessionDep,
    user: AdminDep,
    ip: ClientIpDep,
) -> OkResponse:
    source = await _load_owned(session, user, source_id)

    # Triggers, zones, and events cascade. Media objects are left to the retention reaper
    # rather than deleted inline — a source with months of clips would time out the request.
    await session.delete(source)

    await audit.record(
        session,
        action="source.deleted",
        target_type="camera_source",
        target_id=source_id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
    )
    await session.commit()

    await _notify_ingest(request, "REMOVE", source_id, user.org_id)
    return OkResponse()


# ---------------------------------------------------------------- zones


@router.post("/{source_id}/zones", response_model=ZoneOut, status_code=status.HTTP_201_CREATED)
async def create_zone(
    source_id: str,
    body: ZoneCreate,
    request: Request,
    session: SessionDep,
    user: AdminDep,
) -> ZoneOut:
    await _load_owned(session, user, source_id)

    zone = Zone(
        source_id=source_id,
        name=body.name,
        polygon=[p.model_dump() for p in body.polygon],
        color=body.color,
    )
    session.add(zone)
    await session.flush()

    await audit.record(
        session,
        action="zone.created",
        target_type="zone",
        target_id=zone.id,
        org_id=user.org_id,
        actor_id=user.id,
        metadata={"sourceId": source_id, "name": body.name},
    )
    await session.commit()

    await _notify_ingest(request, "RELOAD_TRIGGERS", source_id, user.org_id)
    return _zone_out(zone)


@router.patch("/{source_id}/zones/{zone_id}", response_model=ZoneOut)
async def update_zone(
    source_id: str,
    zone_id: str,
    body: ZoneUpdate,
    request: Request,
    session: SessionDep,
    user: AdminDep,
) -> ZoneOut:
    await _load_owned(session, user, source_id)

    zone = (
        await session.execute(
            sa.select(Zone).where(Zone.id == zone_id, Zone.source_id == source_id)
        )
    ).scalar_one_or_none()
    if zone is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Zone not found")

    if body.name is not None:
        zone.name = body.name
    if body.color is not None:
        zone.color = body.color
    if body.polygon is not None:
        zone.polygon = [p.model_dump() for p in body.polygon]

    await session.commit()
    await _notify_ingest(request, "RELOAD_TRIGGERS", source_id, user.org_id)
    return _zone_out(zone)


@router.delete("/{source_id}/zones/{zone_id}", response_model=OkResponse)
async def delete_zone(
    source_id: str,
    zone_id: str,
    request: Request,
    session: SessionDep,
    user: AdminDep,
) -> OkResponse:
    await _load_owned(session, user, source_id)

    zone = (
        await session.execute(
            sa.select(Zone)
            .where(Zone.id == zone_id, Zone.source_id == source_id)
            .options(selectinload(Zone.triggers))
        )
    ).scalar_one_or_none()
    if zone is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Zone not found")

    # Deleting a zone out from under a trigger that requires one would silently convert it to
    # whole-frame evaluation — a surprising and far noisier rule.
    if zone.triggers:
        blocking = [
            t.name
            for t in zone.triggers
            if (preset := get_preset(t.preset_id)) is None
            or preset.zone_requirement.value != "UNUSED"
        ]
        if blocking:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"This zone is used by {len(blocking)} trigger(s): "
                    f"{', '.join(blocking[:3])}. Detach it there first."
                ),
            )

    await session.delete(zone)
    await session.commit()
    await _notify_ingest(request, "RELOAD_TRIGGERS", source_id, user.org_id)
    return OkResponse()
