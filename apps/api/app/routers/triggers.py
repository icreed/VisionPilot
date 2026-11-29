"""Triggers and their actions.

This router is where the registries are enforced: a trigger's config must satisfy its preset's
model, an action's config must satisfy its handler's model, and zone requirements are honoured.
Validating here rather than in the schema layer means an error can name the offending preset.
"""

from __future__ import annotations

import logging
from typing import Annotated, Any

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import ValidationError
from sqlalchemy.orm import selectinload
from visionpilot_core.actions import (
    UnknownActionError,
    require_action_handler,
)
from visionpilot_core.constants import RedisKeys, Streams
from visionpilot_core.contracts import SourceControl
from visionpilot_core.enums import ActionType, ZoneRequirement
from visionpilot_core.presets import UnknownPresetError, require_preset

from ..deps import AdminDep, ClientIpDep, CurrentUserDep, SessionDep, require_member
from ..models import CameraSource, Event, Organization, Trigger, TriggerAction, Zone
from ..pagination import Page, paginate
from ..schemas import (
    OkResponse,
    SourceRefOut,
    TriggerActionCreate,
    TriggerActionOut,
    TriggerActionUpdate,
    TriggerCreate,
    TriggerOut,
    TriggerUpdate,
    ZoneOut,
)
from ..services import accounts, audit, devices
from ..services.flags import EvalContext

log = logging.getLogger(__name__)

router = APIRouter(
    prefix="/triggers",
    tags=["triggers"],
    dependencies=[Depends(require_member)],
)

_TRIGGER_LOADS = (
    selectinload(Trigger.zones),
    selectinload(Trigger.actions),
    selectinload(Trigger.source),
)


def _validation_error(exc: ValidationError, message: str) -> HTTPException:
    """Re-shape a Pydantic error into the field-keyed body the web form expects."""
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail={
            "message": message,
            "errors": [
                {
                    "field": ".".join(str(p) for p in err["loc"]) or "(root)",
                    "message": err["msg"],
                }
                for err in exc.errors()
            ],
        },
    )


def _trigger_out(trigger: Trigger, event_count: int = 0) -> TriggerOut:
    return TriggerOut(
        id=trigger.id,
        source_id=trigger.source_id,
        name=trigger.name,
        preset_id=trigger.preset_id,
        enabled=trigger.enabled,
        context_prompt=trigger.context_prompt,
        config=dict(trigger.config or {}),
        confidence_threshold=trigger.confidence_threshold,
        cooldown_seconds=trigger.cooldown_seconds,
        schedule=dict(trigger.schedule) if trigger.schedule else None,
        zones=[
            ZoneOut(
                id=z.id,
                source_id=z.source_id,
                name=z.name,
                color=z.color,
                polygon=list(z.polygon or []),
            )
            for z in trigger.zones
        ],
        actions=[_action_out(a) for a in sorted(trigger.actions, key=lambda a: a.position)],
        source=(
            SourceRefOut(
                id=trigger.source.id,
                name=trigger.source.name,
                status=trigger.source.status,
            )
            if trigger.source is not None
            else None
        ),
        event_count=event_count,
    )


def _action_out(action: TriggerAction) -> TriggerActionOut:
    return TriggerActionOut(
        id=action.id,
        trigger_id=action.trigger_id,
        type=action.type,
        tier=action.tier,
        enabled=action.enabled,
        position=action.position,
        config=dict(action.config or {}),
        include_thumbnail=action.include_thumbnail,
        include_clip=action.include_clip,
        escalate_after_seconds=action.escalate_after_seconds,
    )


def _validate_preset_config(preset_id: str, raw: Any) -> dict[str, Any]:
    try:
        preset = require_preset(preset_id)
    except UnknownPresetError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    try:
        return preset.dump_config(preset.parse_config(raw))
    except ValidationError as exc:
        raise _validation_error(exc, "Invalid preset configuration") from exc


async def _check_relay_device(
    session: SessionDep, org_id: str, action_type: ActionType, config: dict[str, Any]
) -> None:
    """A RELAY action must point at a device in this org that has a fail-safe state."""
    if action_type is not ActionType.RELAY:
        return
    try:
        await devices.validate_relay_action_config(session, org_id, config)
    except devices.DeviceError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


_ACTION_FLAGS = {
    ActionType.WEBHOOK: "feature.webhooks",
    ActionType.PUSH: "feature.push",
    ActionType.VOICE: "feature.voice",
}


async def _check_action_flag(
    request: Request, session: SessionDep, user: CurrentUserDep, action_type: ActionType
) -> None:
    """WEBHOOK, PUSH and VOICE ship dark: refuse to add them while their flag is off."""
    flag = _ACTION_FLAGS.get(action_type)
    if flag is None:
        return
    org = await session.get(Organization, user.org_id)
    ctx = EvalContext(user_id=user.id, org_id=user.org_id, plan=org.plan if org else None)
    if not await request.app.state.flags.is_enabled(session, flag, ctx):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f'The "{action_type.value}" action is not enabled for your organisation.',
        )


def _validate_action_config(action_type: ActionType, raw: Any) -> dict[str, Any]:
    try:
        handler = require_action_handler(action_type)
    except UnknownActionError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f'The "{action_type.value}" action is not available yet. '
                "Implemented: EMAIL, SMS, RELAY, WEBHOOK, PUSH, VOICE."
            ),
        ) from exc
    try:
        return handler.dump_config(handler.parse_config(raw))
    except ValidationError as exc:
        raise _validation_error(exc, "Invalid action configuration") from exc


async def _validate_zones(
    session: SessionDep, source_id: str, zone_ids: list[str], preset_id: str
) -> list[Zone]:
    """Zones must belong to the trigger's own camera, and the preset's requirement honoured.

    A REQUIRED preset saved without a zone would silently become a whole-frame rule that fires
    constantly — the fastest way to make a customer switch the product off.
    """
    preset = require_preset(preset_id)
    unique = list(dict.fromkeys(zone_ids))

    if preset.zone_requirement is ZoneRequirement.REQUIRED and not unique:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f'The "{preset.label}" preset needs at least one zone',
        )
    if preset.zone_requirement is ZoneRequirement.UNUSED and unique:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f'The "{preset.label}" preset does not use zones',
        )
    if not unique:
        return []

    zones = (
        (
            await session.execute(
                sa.select(Zone).where(Zone.id.in_(unique), Zone.source_id == source_id)
            )
        )
        .scalars()
        .all()
    )
    if len(zones) != len(unique):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="One or more zones do not exist on this camera",
        )
    return list(zones)


async def _load_owned(session: SessionDep, user: CurrentUserDep, trigger_id: str) -> Trigger:
    trigger = (
        await session.execute(
            sa.select(Trigger)
            .where(Trigger.id == trigger_id, Trigger.org_id == user.org_id)
            .options(*_TRIGGER_LOADS)
        )
    ).scalar_one_or_none()
    if trigger is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Trigger not found")
    return trigger


async def _reload_ingest(request: Request, source_id: str, org_id: str) -> None:
    bus = getattr(request.app.state, "bus", None)
    if bus is None:
        return
    try:
        await bus.publish(
            Streams.SOURCE_CONTROL,
            SourceControl(action="RELOAD_TRIGGERS", source_id=source_id, org_id=org_id),
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("trigger reload nudge failed for source %s: %s", source_id, exc)


async def _clear_cooldown(request: Request, trigger_id: str) -> None:
    """Drop the suppression window after a config change.

    A cooldown claimed under the old rule should not silently suppress the first event under
    the new one — that reads as "my change did nothing".
    """
    bus = getattr(request.app.state, "bus", None)
    if bus is None:
        return
    try:
        await bus.client.delete(RedisKeys.trigger_cooldown(trigger_id))
    except Exception as exc:  # noqa: BLE001
        log.warning("could not clear cooldown for trigger %s: %s", trigger_id, exc)


# ---------------------------------------------------------------- triggers


@router.get("", response_model=Page[TriggerOut])
async def list_triggers(
    session: SessionDep,
    user: CurrentUserDep,
    source_id: str | None = None,
    limit: Annotated[int | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[TriggerOut]:
    """Keyset paginated (default 50, max 200). Returns ``{items, nextCursor}``."""
    query = (
        sa.select(Trigger, sa.func.count(Event.id))
        .outerjoin(Event, Event.trigger_id == Trigger.id)
        .where(Trigger.org_id == user.org_id)
        .options(*_TRIGGER_LOADS)
        .group_by(Trigger.id)
    )
    if source_id:
        query = query.where(Trigger.source_id == source_id)

    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=Trigger.created_at,
        id_col=Trigger.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={"org": user.org_id, "src": source_id},
    )
    return Page[TriggerOut](
        items=[_trigger_out(trigger, count) for trigger, count in rows],
        next_cursor=next_cursor,
    )


@router.get("/{trigger_id}", response_model=TriggerOut)
async def get_trigger(trigger_id: str, session: SessionDep, user: CurrentUserDep) -> TriggerOut:
    trigger = await _load_owned(session, user, trigger_id)
    count = (
        await session.execute(
            sa.select(sa.func.count(Event.id)).where(Event.trigger_id == trigger_id)
        )
    ).scalar_one()
    return _trigger_out(trigger, count)


@router.post("", response_model=TriggerOut, status_code=status.HTTP_201_CREATED)
async def create_trigger(
    body: TriggerCreate,
    request: Request,
    session: SessionDep,
    user: AdminDep,
    ip: ClientIpDep,
) -> TriggerOut:
    try:
        preset = require_preset(body.preset_id)
    except UnknownPresetError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    source = (
        await session.execute(
            sa.select(CameraSource).where(
                CameraSource.id == body.source_id,
                CameraSource.org_id == user.org_id,
            )
        )
    ).scalar_one_or_none()
    if source is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Camera source not found")

    context = (body.context_prompt or "").strip() or None
    if context and not preset.supports_context:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f'The "{preset.label}" preset does not use added context',
        )

    config = _validate_preset_config(body.preset_id, body.config)
    zones = await _validate_zones(session, body.source_id, body.zone_ids, body.preset_id)

    trigger = Trigger(
        org_id=user.org_id,
        source_id=body.source_id,
        name=body.name,
        preset_id=body.preset_id,
        context_prompt=context,
        config=config,
        # Fall back to the preset's own recommendations rather than arbitrary globals — a fall
        # detector and an intrusion rule want very different bars.
        confidence_threshold=(
            body.confidence_threshold
            if body.confidence_threshold is not None
            else preset.default_confidence_threshold
        ),
        cooldown_seconds=(
            body.cooldown_seconds
            if body.cooldown_seconds is not None
            else preset.default_cooldown_seconds
        ),
        schedule=(body.schedule.model_dump(mode="json", by_alias=True) if body.schedule else None),
        enabled=body.enabled,
    )
    trigger.zones = zones
    session.add(trigger)
    await session.flush()

    await audit.record(
        session,
        action="trigger.created",
        target_type="trigger",
        target_id=trigger.id,
        org_id=user.org_id,
        actor_id=user.id,
        metadata={"presetId": body.preset_id, "sourceId": body.source_id},
        ip=ip,
    )
    await session.commit()

    trigger = await _load_owned(session, user, trigger.id)
    await _reload_ingest(request, body.source_id, user.org_id)
    return _trigger_out(trigger)


@router.patch("/{trigger_id}", response_model=TriggerOut)
async def update_trigger(
    trigger_id: str,
    body: TriggerUpdate,
    request: Request,
    session: SessionDep,
    user: AdminDep,
    ip: ClientIpDep,
) -> TriggerOut:
    trigger = await _load_owned(session, user, trigger_id)
    preset = require_preset(trigger.preset_id)
    changed: list[str] = []

    if body.name is not None:
        trigger.name = body.name
        changed.append("name")
    if body.enabled is not None:
        trigger.enabled = body.enabled
        changed.append("enabled")
    if body.confidence_threshold is not None:
        trigger.confidence_threshold = body.confidence_threshold
        changed.append("confidenceThreshold")
    if body.cooldown_seconds is not None:
        trigger.cooldown_seconds = body.cooldown_seconds
        changed.append("cooldownSeconds")

    # `is not None` would make clearing a schedule impossible, so presence in the payload is
    # what matters here.
    fields_set = body.model_fields_set
    if "schedule" in fields_set:
        trigger.schedule = (
            body.schedule.model_dump(mode="json", by_alias=True) if body.schedule else None
        )
        changed.append("schedule")

    if "context_prompt" in fields_set or "contextPrompt" in fields_set:
        context = (body.context_prompt or "").strip() or None
        if context and not preset.supports_context:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f'The "{preset.label}" preset does not use added context',
            )
        trigger.context_prompt = context
        changed.append("contextPrompt")

    if body.config is not None:
        trigger.config = _validate_preset_config(trigger.preset_id, body.config)
        changed.append("config")

    if body.zone_ids is not None:
        trigger.zones = await _validate_zones(
            session, trigger.source_id, body.zone_ids, trigger.preset_id
        )
        changed.append("zones")

    await audit.record(
        session,
        action="trigger.updated",
        target_type="trigger",
        target_id=trigger_id,
        org_id=user.org_id,
        actor_id=user.id,
        metadata={"fields": changed},
        ip=ip,
    )
    await session.commit()

    await _clear_cooldown(request, trigger_id)
    await _reload_ingest(request, trigger.source_id, user.org_id)

    trigger = await _load_owned(session, user, trigger_id)
    return _trigger_out(trigger)


@router.delete("/{trigger_id}", response_model=OkResponse)
async def delete_trigger(
    trigger_id: str,
    request: Request,
    session: SessionDep,
    user: AdminDep,
    ip: ClientIpDep,
) -> OkResponse:
    trigger = await _load_owned(session, user, trigger_id)
    source_id = trigger.source_id

    await session.delete(trigger)
    await audit.record(
        session,
        action="trigger.deleted",
        target_type="trigger",
        target_id=trigger_id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
    )
    await session.commit()

    await _clear_cooldown(request, trigger_id)
    await _reload_ingest(request, source_id, user.org_id)
    return OkResponse()


# ---------------------------------------------------------------- actions


@router.post(
    "/{trigger_id}/actions",
    response_model=TriggerActionOut,
    status_code=status.HTTP_201_CREATED,
)
async def add_action(
    request: Request,
    trigger_id: str,
    body: TriggerActionCreate,
    session: SessionDep,
    user: AdminDep,
    ip: ClientIpDep,
) -> TriggerActionOut:
    trigger = await _load_owned(session, user, trigger_id)
    handler = None
    try:
        handler = require_action_handler(body.type)
    except UnknownActionError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f'The "{body.type.value}" action is not available yet. '
                "Implemented: EMAIL, SMS, RELAY, WEBHOOK, PUSH, VOICE."
            ),
        ) from None

    await _check_action_flag(request, session, user, body.type)
    await accounts.require_verified_for_message_action(
        request, session, user.id, user.org_id, body.type
    )
    config = _validate_action_config(body.type, body.config)
    await _check_relay_device(session, user.org_id, body.type, config)

    if body.include_clip and not handler.supports_clip:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{handler.label} cannot carry a video clip",
        )
    if body.include_thumbnail and not handler.supports_thumbnail:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{handler.label} cannot carry a snapshot",
        )

    position = (
        body.position
        if body.position is not None
        else (
            await session.execute(
                sa.select(sa.func.count(TriggerAction.id)).where(
                    TriggerAction.trigger_id == trigger_id
                )
            )
        ).scalar_one()
    )

    action = TriggerAction(
        trigger_id=trigger_id,
        type=body.type,
        # Tier comes from the handler, never from the request — otherwise a client could
        # downgrade a lock action to NOTIFY and skip human confirmation entirely.
        tier=handler.tier,
        config=config,
        include_thumbnail=body.include_thumbnail,
        include_clip=body.include_clip,
        escalate_after_seconds=body.escalate_after_seconds,
        position=position,
        enabled=body.enabled,
    )
    session.add(action)
    await session.flush()

    await audit.record(
        session,
        action="trigger_action.created",
        target_type="trigger_action",
        target_id=action.id,
        org_id=user.org_id,
        actor_id=user.id,
        metadata={
            "triggerId": trigger_id,
            "type": body.type.value,
            "tier": handler.tier.value,
        },
        ip=ip,
    )
    await session.commit()
    _ = trigger  # loaded for the ownership check
    return _action_out(action)


@router.patch("/{trigger_id}/actions/{action_id}", response_model=TriggerActionOut)
async def update_action(
    request: Request,
    trigger_id: str,
    action_id: str,
    body: TriggerActionUpdate,
    session: SessionDep,
    user: AdminDep,
) -> TriggerActionOut:
    await _load_owned(session, user, trigger_id)

    action = (
        await session.execute(
            sa.select(TriggerAction).where(
                TriggerAction.id == action_id,
                TriggerAction.trigger_id == trigger_id,
            )
        )
    ).scalar_one_or_none()
    if action is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Trigger action not found"
        )

    if body.config is not None or body.enabled:
        # Enabling an existing message action counts as creating one.
        await accounts.require_verified_for_message_action(
            request, session, user.id, user.org_id, action.type
        )
    if body.config is not None:
        await _check_action_flag(request, session, user, action.type)
        action.config = _validate_action_config(action.type, body.config)
        await _check_relay_device(session, user.org_id, action.type, action.config)
    for field in ("include_thumbnail", "include_clip", "enabled", "position"):
        value = getattr(body, field)
        if value is not None:
            setattr(action, field, value)
    if "escalate_after_seconds" in body.model_fields_set:
        action.escalate_after_seconds = body.escalate_after_seconds

    await session.commit()
    return _action_out(action)


@router.delete("/{trigger_id}/actions/{action_id}", response_model=OkResponse)
async def delete_action(
    trigger_id: str,
    action_id: str,
    session: SessionDep,
    user: AdminDep,
) -> OkResponse:
    await _load_owned(session, user, trigger_id)

    action = (
        await session.execute(
            sa.select(TriggerAction).where(
                TriggerAction.id == action_id,
                TriggerAction.trigger_id == trigger_id,
            )
        )
    ).scalar_one_or_none()
    if action is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Trigger action not found"
        )

    await session.delete(action)
    await session.commit()
    return OkResponse()
