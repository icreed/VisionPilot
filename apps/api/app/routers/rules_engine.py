"""Rules engine: arming modes, sensor inputs and rules.

Behind ``feature.rules_engine`` and answers 404 while it is off. Reads need MEMBER. Changing the
arming mode needs MEMBER too (a household member arms the house), everything else needs ADMIN.
Every query carries ``org_id``, so another organisation's id looks like one that does not exist.
Lists use keyset pagination and return ``{items, nextCursor}``.
"""

from __future__ import annotations

from typing import Annotated, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, status
from visionpilot_core.contracts import Schedule
from visionpilot_core.enums import ArmingSource
from visionpilot_core.rules import ExpressionError, parse_expression

from ..deps import (
    AdminDep,
    ClientIpDep,
    CurrentUserDep,
    SessionDep,
    UserAgentDep,
    require_flag,
    require_member,
)
from ..models import (
    ArmingSchedule,
    Rule,
    RuleFiring,
    SensorHistory,
    SensorInput,
    Trigger,
)
from ..pagination import Page, paginate
from ..schemas import (
    ArmingOut,
    ArmingScheduleCreate,
    ArmingScheduleOut,
    ArmingScheduleUpdate,
    ArmingSet,
    OkResponse,
    RuleCreate,
    RuleFiringOut,
    RuleOut,
    RuleUpdate,
    RuleValidateOut,
    RuleValidateRequest,
    SensorHistoryOut,
    SensorOut,
    SensorUpdate,
)
from ..services import audit, rules_engine

FLAG = "feature.rules_engine"

router = APIRouter(
    tags=["rules-engine"],
    dependencies=[Depends(require_member), Depends(require_flag(FLAG))],
)

MAX_SCHEDULE_RANGES = 14


def _bad(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)


def _not_found(what: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"{what} not found")


def _schedule_dict(schedule: Schedule | None) -> dict[str, Any] | None:
    """Validate a weekly window and return its stored form."""
    if schedule is None:
        return None
    if schedule.tz is not None:
        try:
            ZoneInfo(schedule.tz)
        except (ZoneInfoNotFoundError, ValueError):
            raise _bad(f"Unknown time zone '{schedule.tz}'") from None
    if any(d < 1 or d > 7 for d in schedule.days or []):
        raise _bad("Schedule days are ISO weekdays 1 (Monday) to 7 (Sunday)")
    ranges = schedule.ranges or []
    if len(ranges) > MAX_SCHEDULE_RANGES:
        raise _bad(f"At most {MAX_SCHEDULE_RANGES} time ranges")
    for window in ranges:
        for value in (window.start, window.end):
            parts = value.split(":")
            if (
                len(parts) != 2
                or not all(p.isdigit() and len(p) == 2 for p in parts)
                or int(parts[0]) > 23
                or int(parts[1]) > 59
            ):
                raise _bad("Times must be HH:MM, 00:00 to 23:59")
    return schedule.model_dump(mode="json", by_alias=True)


# ---------------------------------------------------------------- arming


@router.get("/arming", response_model=ArmingOut)
async def get_arming(session: SessionDep, user: CurrentUserDep) -> ArmingOut:
    state = await rules_engine.get_arming(session, user.org_id)
    await session.commit()
    return ArmingOut(
        mode=state.mode,
        changed_at=state.changed_at,
        changed_by_source=state.changed_by_source,
        changed_by_id=state.changed_by_id,
    )


@router.put("/arming", response_model=ArmingOut)
async def set_arming(
    body: ArmingSet,
    session: SessionDep,
    user: CurrentUserDep,
    ip: ClientIpDep,
    agent: UserAgentDep,
) -> ArmingOut:
    state, _ = await rules_engine.set_arming(
        session,
        user.org_id,
        body.mode,
        ArmingSource.APP,
        actor_id=user.id,
        ip=ip,
        user_agent=agent,
    )
    await session.commit()
    return ArmingOut(
        mode=state.mode,
        changed_at=state.changed_at,
        changed_by_source=state.changed_by_source,
        changed_by_id=state.changed_by_id,
    )


def _schedule_out(row: ArmingSchedule) -> ArmingScheduleOut:
    return ArmingScheduleOut(
        id=row.id,
        name=row.name,
        mode=row.mode,
        schedule=dict(row.schedule),
        enabled=row.enabled,
        created_at=row.created_at,
    )


async def _load_schedule(session: SessionDep, org_id: str, schedule_id: str) -> ArmingSchedule:
    row = (
        await session.execute(
            sa.select(ArmingSchedule).where(
                ArmingSchedule.id == schedule_id, ArmingSchedule.org_id == org_id
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise _not_found("Arming schedule")
    return row


@router.get("/arming/schedules", response_model=Page[ArmingScheduleOut])
async def list_arming_schedules(
    session: SessionDep,
    user: CurrentUserDep,
    limit: Annotated[int | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[ArmingScheduleOut]:
    rows, next_cursor = await paginate(
        session,
        sa.select(ArmingSchedule).where(ArmingSchedule.org_id == user.org_id),
        sort_col=ArmingSchedule.created_at,
        id_col=ArmingSchedule.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={"org": user.org_id},
    )
    return Page[ArmingScheduleOut](
        items=[_schedule_out(r[0]) for r in rows], next_cursor=next_cursor
    )


@router.post(
    "/arming/schedules", response_model=ArmingScheduleOut, status_code=status.HTTP_201_CREATED
)
async def create_arming_schedule(
    body: ArmingScheduleCreate, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> ArmingScheduleOut:
    count = (
        await session.execute(
            sa.select(sa.func.count())
            .select_from(ArmingSchedule)
            .where(ArmingSchedule.org_id == user.org_id)
        )
    ).scalar_one()
    if count >= rules_engine.MAX_ARMING_SCHEDULES_PER_ORG:
        raise _bad(
            f"At most {rules_engine.MAX_ARMING_SCHEDULES_PER_ORG} arming schedules per organisation"
        )
    row = ArmingSchedule(
        org_id=user.org_id,
        name=body.name,
        mode=body.mode,
        schedule=_schedule_dict(body.schedule) or {},
        enabled=body.enabled,
    )
    session.add(row)
    await session.flush()
    await audit.record(
        session,
        action="arming.schedule_created",
        target_type="arming_schedule",
        target_id=row.id,
        org_id=user.org_id,
        actor_id=user.id,
        metadata={"mode": row.mode.value},
        ip=ip,
    )
    await session.commit()
    return _schedule_out(row)


@router.patch("/arming/schedules/{schedule_id}", response_model=ArmingScheduleOut)
async def update_arming_schedule(
    schedule_id: str,
    body: ArmingScheduleUpdate,
    session: SessionDep,
    user: AdminDep,
    ip: ClientIpDep,
) -> ArmingScheduleOut:
    row = await _load_schedule(session, user.org_id, schedule_id)
    fields = body.model_fields_set
    if body.name is not None:
        row.name = body.name
    if body.mode is not None:
        row.mode = body.mode
    if "schedule" in fields and body.schedule is not None:
        row.schedule = _schedule_dict(body.schedule) or {}
    if body.enabled is not None:
        row.enabled = body.enabled
    await session.flush()
    await audit.record(
        session,
        action="arming.schedule_updated",
        target_type="arming_schedule",
        target_id=row.id,
        org_id=user.org_id,
        actor_id=user.id,
        metadata={"fields": sorted(fields)},
        ip=ip,
    )
    await session.commit()
    return _schedule_out(row)


@router.delete("/arming/schedules/{schedule_id}", response_model=OkResponse)
async def delete_arming_schedule(
    schedule_id: str, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> OkResponse:
    row = await _load_schedule(session, user.org_id, schedule_id)
    await session.delete(row)
    await session.flush()
    await audit.record(
        session,
        action="arming.schedule_deleted",
        target_type="arming_schedule",
        target_id=schedule_id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
    )
    await session.commit()
    return OkResponse()


# ---------------------------------------------------------------- sensors


def _sensor_out(row: SensorInput) -> SensorOut:
    return SensorOut(
        id=row.id,
        device_id=row.device_id,
        name=row.name,
        kind=row.kind,
        active=row.active,
        last_changed_at=row.last_changed_at,
        last_active_at=row.last_active_at,
        last_seen_at=row.last_seen_at,
        arming_mode_on_active=row.arming_mode_on_active,
    )


async def _load_sensor(session: SessionDep, org_id: str, sensor_id: str) -> SensorInput:
    row = (
        await session.execute(
            sa.select(SensorInput).where(SensorInput.id == sensor_id, SensorInput.org_id == org_id)
        )
    ).scalar_one_or_none()
    if row is None:
        raise _not_found("Sensor")
    return row


@router.get("/sensors", response_model=Page[SensorOut])
async def list_sensors(
    session: SessionDep,
    user: CurrentUserDep,
    limit: Annotated[int | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
    device_id: Annotated[str | None, Query(alias="deviceId")] = None,
) -> Page[SensorOut]:
    query = sa.select(SensorInput).where(SensorInput.org_id == user.org_id)
    if device_id is not None:
        query = query.where(SensorInput.device_id == device_id)
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=SensorInput.created_at,
        id_col=SensorInput.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={"org": user.org_id, "device": device_id},
    )
    return Page[SensorOut](items=[_sensor_out(r[0]) for r in rows], next_cursor=next_cursor)


@router.get("/sensors/{sensor_id}", response_model=SensorOut)
async def get_sensor(sensor_id: str, session: SessionDep, user: CurrentUserDep) -> SensorOut:
    return _sensor_out(await _load_sensor(session, user.org_id, sensor_id))


@router.patch("/sensors/{sensor_id}", response_model=SensorOut)
async def update_sensor(
    sensor_id: str, body: SensorUpdate, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> SensorOut:
    row = await _load_sensor(session, user.org_id, sensor_id)
    if "arming_mode_on_active" in body.model_fields_set:
        row.arming_mode_on_active = body.arming_mode_on_active
    await session.flush()
    await audit.record(
        session,
        action="sensor.updated",
        target_type="sensor",
        target_id=row.id,
        org_id=user.org_id,
        actor_id=user.id,
        metadata={
            "armingModeOnActive": row.arming_mode_on_active.value
            if row.arming_mode_on_active
            else None
        },
        ip=ip,
    )
    await session.commit()
    return _sensor_out(row)


@router.get("/sensors/{sensor_id}/history", response_model=Page[SensorHistoryOut])
async def sensor_history(
    sensor_id: str,
    session: SessionDep,
    user: CurrentUserDep,
    limit: Annotated[int | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[SensorHistoryOut]:
    await _load_sensor(session, user.org_id, sensor_id)
    rows, next_cursor = await paginate(
        session,
        sa.select(SensorHistory).where(
            SensorHistory.sensor_id == sensor_id, SensorHistory.org_id == user.org_id
        ),
        sort_col=SensorHistory.at,
        id_col=SensorHistory.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].at, r[0].id),
        filters={"sensor": sensor_id},
    )
    return Page[SensorHistoryOut](
        items=[SensorHistoryOut(id=r[0].id, active=r[0].active, at=r[0].at) for r in rows],
        next_cursor=next_cursor,
    )


# ---------------------------------------------------------------- rules


def _rule_out(row: Rule) -> RuleOut:
    return RuleOut(
        id=row.id,
        name=row.name,
        expression=row.expression,
        enabled=row.enabled,
        trigger_id=row.trigger_id,
        action_trigger_id=row.action_trigger_id,
        modes=list(row.modes or []),
        schedule=dict(row.schedule) if row.schedule else None,
        confidence_boost=row.confidence_boost,
        cooldown_seconds=row.cooldown_seconds,
        last_fired_at=row.last_fired_at,
        created_at=row.created_at,
    )


def _check_expression(text: str) -> None:
    try:
        parse_expression(text)
    except ExpressionError as exc:
        raise _bad(f"Invalid expression: {exc}") from exc


async def _check_trigger(session: SessionDep, org_id: str, trigger_id: str | None) -> None:
    if trigger_id is None:
        return
    found = (
        await session.execute(
            sa.select(Trigger.id).where(Trigger.id == trigger_id, Trigger.org_id == org_id)
        )
    ).scalar_one_or_none()
    if found is None:
        raise _bad("Trigger not found")
    count = (
        await session.execute(
            sa.select(sa.func.count()).select_from(Rule).where(Rule.trigger_id == trigger_id)
        )
    ).scalar_one()
    if count >= rules_engine.MAX_RULES_PER_TRIGGER:
        raise _bad(f"At most {rules_engine.MAX_RULES_PER_TRIGGER} rules per trigger")


async def _check_action_trigger(
    session: SessionDep, org_id: str, action_trigger_id: str | None, trigger_id: str | None
) -> None:
    if action_trigger_id is None:
        return
    if trigger_id is not None:
        raise _bad(
            "A rule attached to a trigger cannot also run actions; leave actionTriggerId empty"
        )
    found = (
        await session.execute(
            sa.select(Trigger.id).where(Trigger.id == action_trigger_id, Trigger.org_id == org_id)
        )
    ).scalar_one_or_none()
    if found is None:
        raise _bad("Action trigger not found")


async def _load_rule(session: SessionDep, org_id: str, rule_id: str) -> Rule:
    row = (
        await session.execute(sa.select(Rule).where(Rule.id == rule_id, Rule.org_id == org_id))
    ).scalar_one_or_none()
    if row is None:
        raise _not_found("Rule")
    return row


@router.post("/rules/validate", response_model=RuleValidateOut)
async def validate_rule(body: RuleValidateRequest) -> RuleValidateOut:
    """Check an expression without saving it, so an editor can show the error inline."""
    try:
        compiled = parse_expression(body.expression)
    except ExpressionError as exc:
        return RuleValidateOut(valid=False, error=str(exc))
    return RuleValidateOut(valid=True, window_seconds=compiled.window_seconds)


@router.get("/rules/firings", response_model=Page[RuleFiringOut])
async def list_firings(
    session: SessionDep,
    user: CurrentUserDep,
    limit: Annotated[int | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
    rule_id: Annotated[str | None, Query(alias="ruleId")] = None,
) -> Page[RuleFiringOut]:
    query = sa.select(RuleFiring).where(RuleFiring.org_id == user.org_id)
    if rule_id is not None:
        query = query.where(RuleFiring.rule_id == rule_id)
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=RuleFiring.fired_at,
        id_col=RuleFiring.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].fired_at, r[0].id),
        filters={"org": user.org_id, "rule": rule_id},
    )
    return Page[RuleFiringOut](
        items=[
            RuleFiringOut(
                id=r[0].id,
                rule_id=r[0].rule_id,
                fired_at=r[0].fired_at,
                arming_mode=r[0].arming_mode,
            )
            for r in rows
        ],
        next_cursor=next_cursor,
    )


@router.get("/rules", response_model=Page[RuleOut])
async def list_rules(
    session: SessionDep,
    user: CurrentUserDep,
    limit: Annotated[int | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
    trigger_id: Annotated[str | None, Query(alias="triggerId")] = None,
) -> Page[RuleOut]:
    query = sa.select(Rule).where(Rule.org_id == user.org_id)
    if trigger_id is not None:
        query = query.where(Rule.trigger_id == trigger_id)
    rows, next_cursor = await paginate(
        session,
        query,
        sort_col=Rule.created_at,
        id_col=Rule.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].created_at, r[0].id),
        filters={"org": user.org_id, "trigger": trigger_id},
    )
    return Page[RuleOut](items=[_rule_out(r[0]) for r in rows], next_cursor=next_cursor)


@router.post("/rules", response_model=RuleOut, status_code=status.HTTP_201_CREATED)
async def create_rule(
    body: RuleCreate, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> RuleOut:
    _check_expression(body.expression)
    await _check_trigger(session, user.org_id, body.trigger_id)
    await _check_action_trigger(session, user.org_id, body.action_trigger_id, body.trigger_id)
    count = (
        await session.execute(
            sa.select(sa.func.count()).select_from(Rule).where(Rule.org_id == user.org_id)
        )
    ).scalar_one()
    if count >= rules_engine.MAX_RULES_PER_ORG:
        raise _bad(f"At most {rules_engine.MAX_RULES_PER_ORG} rules per organisation")
    row = Rule(
        org_id=user.org_id,
        trigger_id=body.trigger_id,
        action_trigger_id=body.action_trigger_id,
        name=body.name,
        enabled=body.enabled,
        expression=body.expression,
        modes=[m.value for m in dict.fromkeys(body.modes)],
        schedule=_schedule_dict(body.schedule),
        confidence_boost=body.confidence_boost,
        cooldown_seconds=body.cooldown_seconds,
    )
    session.add(row)
    await session.flush()
    await audit.record(
        session,
        action="rule.created",
        target_type="rule",
        target_id=row.id,
        org_id=user.org_id,
        actor_id=user.id,
        metadata={
            "name": row.name,
            "triggerId": row.trigger_id,
            "actionTriggerId": row.action_trigger_id,
        },
        ip=ip,
    )
    await session.commit()
    return _rule_out(row)


@router.get("/rules/{rule_id}", response_model=RuleOut)
async def get_rule(rule_id: str, session: SessionDep, user: CurrentUserDep) -> RuleOut:
    return _rule_out(await _load_rule(session, user.org_id, rule_id))


@router.patch("/rules/{rule_id}", response_model=RuleOut)
async def update_rule(
    rule_id: str, body: RuleUpdate, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> RuleOut:
    row = await _load_rule(session, user.org_id, rule_id)
    fields = body.model_fields_set
    if body.expression is not None:
        _check_expression(body.expression)
        row.expression = body.expression
        row.last_result = False
    if "trigger_id" in fields:
        if body.trigger_id != row.trigger_id:
            await _check_trigger(session, user.org_id, body.trigger_id)
        row.trigger_id = body.trigger_id
        row.last_result = False
        if body.trigger_id is not None and "action_trigger_id" not in fields:
            row.action_trigger_id = None
    if "action_trigger_id" in fields:
        await _check_action_trigger(session, user.org_id, body.action_trigger_id, row.trigger_id)
        row.action_trigger_id = body.action_trigger_id
    if body.name is not None:
        row.name = body.name
    if body.enabled is not None:
        row.enabled = body.enabled
    if body.modes is not None:
        row.modes = [m.value for m in dict.fromkeys(body.modes)]
    if "schedule" in fields:
        row.schedule = _schedule_dict(body.schedule)
    if body.confidence_boost is not None:
        row.confidence_boost = body.confidence_boost
    if body.cooldown_seconds is not None:
        row.cooldown_seconds = body.cooldown_seconds
    await session.flush()
    await audit.record(
        session,
        action="rule.updated",
        target_type="rule",
        target_id=row.id,
        org_id=user.org_id,
        actor_id=user.id,
        metadata={"fields": sorted(fields)},
        ip=ip,
    )
    await session.commit()
    return _rule_out(row)


@router.delete("/rules/{rule_id}", response_model=OkResponse)
async def delete_rule(
    rule_id: str, session: SessionDep, user: AdminDep, ip: ClientIpDep
) -> OkResponse:
    row = await _load_rule(session, user.org_id, rule_id)
    await session.delete(row)
    await session.flush()
    await audit.record(
        session,
        action="rule.deleted",
        target_type="rule",
        target_id=rule_id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
    )
    await session.commit()
    return OkResponse()
