"""Phase 4 rules engine: flag, arming, sensor inputs, rules, worker, trigger gate."""

# ruff: noqa: F811 - the device-test ``env`` fixture is imported and then requested by name

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from test_devices import (  # noqa: F401 - env fixture reused from device tests
    NO_CONFIRM,
    _create,
    _online_device,
    _provision,
    env,
)
from visionpilot_core.devices import protocol
from visionpilot_core.enums import (
    ActionTier,
    ActionType,
    DeliveryStatus,
    EventStatus,
    PipelineStage,
)

from app.models import (
    ActionDelivery,
    ArmingState,
    AuditLog,
    Event,
    Rule,
    RuleFiring,
    SensorHistory,
    SensorInput,
    Trigger,
    TriggerAction,
)
from app.services import rules_engine
from app.services.flags import ensure_defaults
from app.services.orchestrator import ActionOrchestrator

KEY = "feature.rules_engine"


async def _set_flag(client: AsyncClient, session_factory, enabled: bool = True) -> None:  # noqa: ANN001
    async with session_factory() as session:
        await ensure_defaults(session)
        await session.execute(
            sa.text("UPDATE feature_flags SET enabled = :e WHERE key = :k"),
            {"e": 1 if enabled else 0, "k": KEY},
        )
        await session.commit()
    client._app.state.flags.invalidate()  # type: ignore[attr-defined]


@pytest.fixture
async def rules_on(env, session_factory):  # noqa: ANN001, ANN201
    await _set_flag(env.client, session_factory)
    return env


@pytest.fixture(autouse=True)
def _no_history_debounce(monkeypatch):  # noqa: ANN001, ANN202
    # Tests send several changes within one second; the debounce has its own test.
    monkeypatch.setattr(rules_engine, "SENSOR_HISTORY_MIN_GAP_SECONDS", 0)


async def _audit(session_factory, action: str) -> list[AuditLog]:  # noqa: ANN001
    async with session_factory() as session:
        return list(
            (await session.execute(sa.select(AuditLog).where(AuditLog.action == action)))
            .scalars()
            .all()
        )


def _sensor(name: str, active: bool, kind: str = "CONTACT") -> protocol.SensorReading:
    return protocol.SensorReading(name=name, kind=kind, active=active)  # type: ignore[arg-type]


async def _sensor_device(env, owner, seeded):  # noqa: ANN001, ANN202
    device = await _create(env, owner, name="Hall board")
    sim = await _provision(env, owner, device, seeded)
    await sim.heartbeat()
    return device, sim


# ------------------------------------------------------------------ flag and isolation


class TestFlag:
    async def test_every_route_is_404_while_the_flag_is_off(
        self, client: AsyncClient, seeded: dict, auth
    ) -> None:
        owner = await auth(seeded["owner_email"])
        for method, path in (
            ("GET", "/api/arming"),
            ("PUT", "/api/arming"),
            ("GET", "/api/arming/schedules"),
            ("GET", "/api/sensors"),
            ("GET", "/api/rules"),
            ("POST", "/api/rules/validate"),
            ("GET", "/api/rules/firings"),
        ):
            response = await client.request(method, path, headers=owner, json={})
            assert response.status_code == 404, (method, path)

    async def test_flag_is_registered_off_and_admin_can_enable_it_for_one_org(
        self,
        client: AsyncClient,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        staff = await auth(seeded["staff_email"])
        listing = (await client.get("/api/admin/flags", headers=staff)).json()
        flag = next(f for f in listing["items"] if f["key"] == KEY)
        assert flag["enabled"] is False and flag["kind"] == "feature"
        created = await client.post(
            f"/api/admin/flags/{KEY}/rules",
            json={"scope": "org", "scopeRef": seeded["org_id"], "enabled": True, "reason": "pilot"},
            headers=staff,
        )
        assert created.status_code == 201, created.text
        owner = await auth(seeded["owner_email"])
        intruder = await auth(seeded["intruder_email"])
        assert (await client.get("/api/arming", headers=owner)).status_code == 200
        assert (await client.get("/api/arming", headers=intruder)).status_code == 404


class TestIsolationAndRoles:
    async def test_other_org_cannot_see_or_touch_anything(
        self,
        rules_on,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        env = rules_on
        owner = await auth(seeded["owner_email"])
        intruder = await auth(seeded["intruder_email"])
        async with session_factory() as session:
            await session.execute(
                sa.text(
                    "INSERT INTO feature_flag_rules (id, flag_key, scope, scope_ref, enabled, "
                    "rollout_percent, created_at, updated_at) VALUES ('r1', :k, 'org', :o, 1, 100, "
                    "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                ),
                {"k": KEY, "o": seeded["other_org_id"]},
            )
            await session.commit()
        env.client._app.state.flags.invalidate()  # noqa: SLF001
        rule = (
            await env.client.post(
                "/api/rules", headers=owner, json={"name": "r", "expression": "true"}
            )
        ).json()
        for method, path in (
            ("GET", f"/api/rules/{rule['id']}"),
            ("PATCH", f"/api/rules/{rule['id']}"),
            ("DELETE", f"/api/rules/{rule['id']}"),
        ):
            response = await env.client.request(method, path, headers=intruder, json={})
            assert response.status_code == 404, (method, path)
        assert (await env.client.get("/api/rules", headers=intruder)).json()["items"] == []
        # A trigger from another org cannot be attached.
        async with session_factory() as session:
            trigger = Trigger(
                org_id=seeded["org_id"],
                source_id=seeded["source_id"],
                name="t",
                preset_id="person_in_zone",
                config={},
            )
            session.add(trigger)
            await session.commit()
        bad = await env.client.post(
            "/api/rules",
            headers=intruder,
            json={"name": "x", "expression": "true", "triggerId": trigger.id},
        )
        assert bad.status_code == 400

    async def test_member_reads_and_arms_but_cannot_write_rules(
        self, rules_on, seeded: dict, auth
    ) -> None:
        env = rules_on
        member = await auth(seeded["member_email"])
        assert (await env.client.get("/api/rules", headers=member)).status_code == 200
        assert (
            await env.client.put("/api/arming", headers=member, json={"mode": "AWAY"})
        ).status_code == 200
        for method, path, body in (
            ("POST", "/api/rules", {"name": "r", "expression": "true"}),
            ("POST", "/api/arming/schedules", {"name": "n", "mode": "NIGHT", "schedule": {}}),
        ):
            assert (
                await env.client.request(method, path, headers=member, json=body)
            ).status_code == 403


# ------------------------------------------------------------------ P4-01 conditions


class TestConditions:
    async def test_valid_rule_round_trips_and_is_audited(
        self,
        rules_on,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        env = rules_on
        owner = await auth(seeded["owner_email"])
        response = await env.client.post(
            "/api/rules",
            headers=owner,
            json={
                "name": "Door while away",
                "expression": 'arming.mode == "away" and sensor_then_event("Front door", "Hall", 30)',
                "modes": ["AWAY"],
                "confidenceBoost": 0.1,
            },
        )
        assert response.status_code == 201, response.text
        body = response.json()
        assert body["modes"] == ["AWAY"] and body["confidenceBoost"] == 0.1
        assert len(await _audit(session_factory, "rule.created")) == 1

    @pytest.mark.parametrize(
        "expression",
        [
            "__import__('os').system('id')",
            "open('x')",
            "().__class__.__bases__",
            "1 +",
            "sensor_active_within('a', 100000)",
            "true or " * 80 + "true",
            "(" * 12 + "true" + ")" * 12,
        ],
    )
    async def test_hostile_or_oversized_expressions_are_rejected(
        self, rules_on, seeded: dict, auth, expression: str
    ) -> None:
        env = rules_on
        owner = await auth(seeded["owner_email"])
        response = await env.client.post(
            "/api/rules", headers=owner, json={"name": "x", "expression": expression}
        )
        assert response.status_code in (400, 422)
        assert (await env.client.get("/api/rules", headers=owner)).json()["items"] == []

    async def test_validate_endpoint_reports_errors_without_saving(
        self, rules_on, seeded: dict, auth
    ) -> None:
        env = rules_on
        owner = await auth(seeded["owner_email"])
        bad = (
            await env.client.post(
                "/api/rules/validate", headers=owner, json={"expression": "nope('x')"}
            )
        ).json()
        assert bad["valid"] is False and "Unknown function" in bad["error"]
        good = (
            await env.client.post(
                "/api/rules/validate",
                headers=owner,
                json={"expression": "recent_event('Hall', 45)"},
            )
        ).json()
        assert good == {"valid": True, "error": None, "windowSeconds": 45}

    async def test_update_revalidates_and_lists_are_keyset_paginated(
        self, rules_on, seeded: dict, auth
    ) -> None:
        env = rules_on
        owner = await auth(seeded["owner_email"])
        ids = []
        for i in range(5):
            r = await env.client.post(
                "/api/rules", headers=owner, json={"name": f"r{i}", "expression": "true"}
            )
            ids.append(r.json()["id"])
        bad = await env.client.patch(
            f"/api/rules/{ids[0]}", headers=owner, json={"expression": "import os"}
        )
        assert bad.status_code == 400
        seen: list[str] = []
        cursor = None
        for _ in range(5):
            params = {"limit": 2, **({"cursor": cursor} if cursor else {})}
            page = (await env.client.get("/api/rules", headers=owner, params=params)).json()
            seen += [r["id"] for r in page["items"]]
            cursor = page["nextCursor"]
            if cursor is None:
                break
        assert sorted(seen) == sorted(ids)
        assert (
            await env.client.get("/api/rules", headers=owner, params={"cursor": "x.y"})
        ).status_code == 400


# ------------------------------------------------------------------ P4-02 and P4-03


class TestArmingAndSchedules:
    async def test_app_change_is_audited_once_per_real_change(
        self,
        rules_on,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        env = rules_on
        owner = await auth(seeded["owner_email"])
        assert (await env.client.get("/api/arming", headers=owner)).json()["mode"] == "HOME"
        for mode in ("AWAY", "AWAY", "NIGHT"):
            response = await env.client.put("/api/arming", headers=owner, json={"mode": mode})
            assert response.status_code == 200
        rows = await _audit(session_factory, "arming.changed")
        assert [r.metadata_json["to"] for r in rows] == ["AWAY", "NIGHT"]
        assert rows[0].metadata_json["from"] == "HOME" and rows[0].metadata_json["source"] == "APP"
        assert rows[0].actor_id is not None
        bad = await env.client.put("/api/arming", headers=owner, json={"mode": "PANIC"})
        assert bad.status_code == 422

    async def test_schedule_validation(self, rules_on, seeded: dict, auth) -> None:
        env = rules_on
        owner = await auth(seeded["owner_email"])
        for schedule in (
            {"tz": "Mars/Base"},
            {"days": [0]},
            {"days": [8]},
            {"ranges": [{"from": "25:00", "to": "06:00"}]},
            {"ranges": [{"from": "9:00", "to": "06:00"}]},
        ):
            response = await env.client.post(
                "/api/arming/schedules",
                headers=owner,
                json={"name": "n", "mode": "NIGHT", "schedule": schedule},
            )
            assert response.status_code == 400, schedule

    async def test_schedule_changes_mode_once_per_window_and_is_audited(
        self,
        rules_on,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        env = rules_on
        owner = await auth(seeded["owner_email"])
        created = await env.client.post(
            "/api/arming/schedules",
            headers=owner,
            json={
                "name": "Nights",
                "mode": "NIGHT",
                "schedule": {"tz": "UTC", "ranges": [{"from": "22:00", "to": "06:00"}]},
            },
        )
        assert created.status_code == 201, created.text
        worker = rules_engine.RulesWorker(env.client._app.state.flags)  # noqa: SLF001
        day = datetime(2026, 3, 10, tzinfo=UTC)

        stats = await worker.tick(day.replace(hour=12))
        assert stats["mode_changes"] == 0
        stats = await worker.tick(day.replace(hour=23))
        assert stats["mode_changes"] == 1
        assert (await env.client.get("/api/arming", headers=owner)).json()["mode"] == "NIGHT"
        # A manual change inside the window sticks.
        await env.client.put("/api/arming", headers=owner, json={"mode": "HOME"})
        await worker.tick(day.replace(hour=23, minute=30))
        assert (await env.client.get("/api/arming", headers=owner)).json()["mode"] == "HOME"
        # The next window applies again.
        await worker.tick(day.replace(hour=12) + timedelta(days=1))
        await worker.tick(day.replace(hour=23) + timedelta(days=1))
        assert (await env.client.get("/api/arming", headers=owner)).json()["mode"] == "NIGHT"
        sources = [
            r.metadata_json["source"] for r in await _audit(session_factory, "arming.changed")
        ]
        assert sources == ["SCHEDULE", "APP", "SCHEDULE"]
        listing = (await env.client.get("/api/arming/schedules", headers=owner)).json()
        assert [s["id"] for s in listing["items"]] == [created.json()["id"]]

    async def test_schedule_follows_the_wall_clock_across_dst(
        self,
        rules_on,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        env = rules_on
        owner = await auth(seeded["owner_email"])
        await env.client.post(
            "/api/arming/schedules",
            headers=owner,
            json={
                "name": "Nights",
                "mode": "NIGHT",
                "schedule": {
                    "tz": "America/New_York",
                    "ranges": [{"from": "22:00", "to": "06:00"}],
                },
            },
        )
        worker = rules_engine.RulesWorker(env.client._app.state.flags)  # noqa: SLF001
        # 2026-03-08 02:00 EST jumps to 03:00 EDT. 02:30Z on Mar 9 is 22:30 EDT, inside.
        await worker.tick(datetime(2026, 3, 9, 1, 30, tzinfo=UTC))  # 21:30 EDT, outside
        assert (await env.client.get("/api/arming", headers=owner)).json()["mode"] == "HOME"
        await worker.tick(datetime(2026, 3, 9, 2, 30, tzinfo=UTC))  # 22:30 EDT, inside
        assert (await env.client.get("/api/arming", headers=owner)).json()["mode"] == "NIGHT"

    async def test_worker_skips_orgs_with_the_flag_off(
        self,
        env,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        owner = await auth(seeded["owner_email"])
        await _set_flag(env.client, session_factory)
        await env.client.post(
            "/api/arming/schedules",
            headers=owner,
            json={"name": "Always", "mode": "AWAY", "schedule": {}},
        )
        await env.client.post("/api/rules", headers=owner, json={"name": "r", "expression": "true"})
        await _set_flag(env.client, session_factory, enabled=False)
        worker = rules_engine.RulesWorker(env.client._app.state.flags)  # noqa: SLF001
        stats = await worker.tick(datetime.now(UTC))
        assert stats == {"orgs": 0, "skipped": 1, "mode_changes": 0, "firings": 0}
        async with session_factory() as session:
            assert (
                await session.execute(sa.select(sa.func.count()).select_from(RuleFiring))
            ).scalar_one() == 0
            state = (await session.execute(sa.select(ArmingState))).scalar_one_or_none()
            assert state is None


# ------------------------------------------------------------------ P4-04 sensors


class TestSensorInputs:
    async def test_signed_report_updates_state_and_history(
        self, rules_on, seeded: dict, auth
    ) -> None:
        env = rules_on
        owner = await auth(seeded["owner_email"])
        device, sim = await _sensor_device(env, owner, seeded)
        await sim.heartbeat(sensors=[_sensor("Front door", False)])
        await sim.heartbeat(sensors=[_sensor("Front door", True)])
        await sim.heartbeat(sensors=[_sensor("Front door", True)])  # no change, no history row
        await sim.heartbeat(sensors=[_sensor("Front door", False)])
        sensors = (await env.client.get("/api/sensors", headers=owner)).json()["items"]
        assert len(sensors) == 1
        door = sensors[0]
        assert door["kind"] == "CONTACT" and door["active"] is False
        assert door["lastActiveAt"] is not None and door["deviceId"] == device["id"]
        history = (
            await env.client.get(f"/api/sensors/{door['id']}/history", headers=owner)
        ).json()["items"]
        assert [h["active"] for h in history] == [False, True, False]

    async def test_flapping_sensor_keeps_state_but_not_every_history_row(
        self, rules_on, seeded: dict, auth, monkeypatch
    ) -> None:  # noqa: ANN001
        monkeypatch.setattr(rules_engine, "SENSOR_HISTORY_MIN_GAP_SECONDS", 60)
        env = rules_on
        owner = await auth(seeded["owner_email"])
        _, sim = await _sensor_device(env, owner, seeded)
        for active in (False, True, False, True, False):
            await sim.heartbeat(sensors=[_sensor("Hall door", active)])
        door = (await env.client.get("/api/sensors", headers=owner)).json()["items"][0]
        assert door["active"] is False
        history = (
            await env.client.get(f"/api/sensors/{door['id']}/history", headers=owner)
        ).json()["items"]
        assert len(history) == 1

    async def test_history_is_keyset_paginated(self, rules_on, seeded: dict, auth) -> None:
        env = rules_on
        owner = await auth(seeded["owner_email"])
        _, sim = await _sensor_device(env, owner, seeded)
        for i in range(6):
            await sim.heartbeat(sensors=[_sensor("Hall motion", i % 2 == 0, "MOTION")])
        sensor_id = (await env.client.get("/api/sensors", headers=owner)).json()["items"][0]["id"]
        seen: list[str] = []
        cursor = None
        for _ in range(10):
            params = {"limit": 2, **({"cursor": cursor} if cursor else {})}
            page = (
                await env.client.get(
                    f"/api/sensors/{sensor_id}/history", headers=owner, params=params
                )
            ).json()
            seen += [h["id"] for h in page["items"]]
            cursor = page["nextCursor"]
            if cursor is None:
                break
        assert len(seen) == 6 and len(set(seen)) == 6
        other = await env.client.get(
            f"/api/sensors/{sensor_id}/history", headers=owner, params={"limit": 2}
        )
        replay = await env.client.get(
            "/api/sensors", headers=owner, params={"cursor": other.json()["nextCursor"]}
        )
        assert replay.status_code == 400  # cursor is bound to its filters

    async def test_unsigned_or_forged_sensor_state_is_ignored(
        self,
        rules_on,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        env = rules_on
        owner = await auth(seeded["owner_email"])
        _, sim = await _sensor_device(env, owner, seeded)
        forged = protocol.build_state_report(
            b"x" * 32,
            device_id=sim.device_id,
            relay_on=False,
            now=datetime.now(UTC) + timedelta(seconds=50),
            sensors=[_sensor("Front door", True)],
        )
        await sim.transport.inject(sim.topic("hb"), forged.model_dump_json().encode())
        async with session_factory() as session:
            assert (
                await session.execute(sa.select(sa.func.count()).select_from(SensorInput))
            ).scalar_one() == 0

    async def test_reports_are_ignored_while_the_flag_is_off_for_the_org(
        self,
        env,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        owner = await auth(seeded["owner_email"])
        _, sim = await _sensor_device(env, owner, seeded)
        await sim.heartbeat(sensors=[_sensor("Front door", True)])
        async with session_factory() as session:
            assert (
                await session.execute(sa.select(sa.func.count()).select_from(SensorInput))
            ).scalar_one() == 0
            assert (
                await session.execute(sa.select(sa.func.count()).select_from(SensorHistory))
            ).scalar_one() == 0

    async def test_device_input_changes_arming_and_is_audited(
        self,
        rules_on,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        env = rules_on
        owner = await auth(seeded["owner_email"])
        _, sim = await _sensor_device(env, owner, seeded)
        await sim.heartbeat(sensors=[_sensor("Keypad away", False)])
        sensor_id = (await env.client.get("/api/sensors", headers=owner)).json()["items"][0]["id"]
        patched = await env.client.patch(
            f"/api/sensors/{sensor_id}", headers=owner, json={"armingModeOnActive": "AWAY"}
        )
        assert patched.json()["armingModeOnActive"] == "AWAY"
        await sim.heartbeat(sensors=[_sensor("Keypad away", True)])
        assert (await env.client.get("/api/arming", headers=owner)).json()["mode"] == "AWAY"
        row = (await _audit(session_factory, "arming.changed"))[-1]
        assert (
            row.metadata_json["source"] == "DEVICE" and row.metadata_json["sensor"] == "Keypad away"
        )
        cleared = await env.client.patch(
            f"/api/sensors/{sensor_id}", headers=owner, json={"armingModeOnActive": None}
        )
        assert cleared.json()["armingModeOnActive"] is None

    async def test_sensor_cap_per_org(self, rules_on, seeded: dict, auth, monkeypatch) -> None:  # noqa: ANN001
        env = rules_on
        monkeypatch.setattr(rules_engine, "MAX_SENSORS_PER_ORG", 2)
        owner = await auth(seeded["owner_email"])
        _, sim = await _sensor_device(env, owner, seeded)
        await sim.heartbeat(sensors=[_sensor(f"s{i}", True) for i in range(4)])
        items = (await env.client.get("/api/sensors", headers=owner)).json()["items"]
        assert len(items) == 2

    async def test_old_history_is_pruned(
        self, rules_on, seeded: dict, auth, session_factory
    ) -> None:  # noqa: ANN001
        env = rules_on
        owner = await auth(seeded["owner_email"])
        _, sim = await _sensor_device(env, owner, seeded)
        await sim.heartbeat(sensors=[_sensor("Door", True)])
        async with session_factory() as session:
            await session.execute(
                sa.update(SensorHistory).values(at=datetime.now(UTC) - timedelta(days=200))
            )
            await session.commit()
        worker = rules_engine.RulesWorker(env.client._app.state.flags)  # noqa: SLF001
        assert await worker.prune() == 1

    async def test_prune_keeps_going_past_one_batch(
        self,
        rules_on,
        seeded: dict,
        auth,
        session_factory,
        monkeypatch,  # noqa: ANN001
    ) -> None:
        monkeypatch.setattr(rules_engine, "PRUNE_BATCH", 2)
        env = rules_on
        owner = await auth(seeded["owner_email"])
        _, sim = await _sensor_device(env, owner, seeded)
        for i in range(5):
            await sim.heartbeat(sensors=[_sensor("Door", i % 2 == 0)])
        async with session_factory() as session:
            await session.execute(
                sa.update(SensorHistory).values(at=datetime.now(UTC) - timedelta(days=200))
            )
            await session.commit()
        worker = rules_engine.RulesWorker(env.client._app.state.flags)  # noqa: SLF001
        assert await worker.prune() == 5


# ------------------------------------------------------------------ P4-05 fusion


async def _make_event(session_factory, seeded, trigger_id: str, at: datetime, key: str) -> None:  # noqa: ANN001
    async with session_factory() as session:
        session.add(
            Event(
                org_id=seeded["org_id"],
                source_id=seeded["source_id"],
                trigger_id=trigger_id,
                status=EventStatus.CONFIRMED,
                stage=PipelineStage.STAGE_2_SPECIALIST,
                confidence=0.8,
                summary="person",
                captured_at=at,
                detected_at=at,
                dedup_key=key,
            )
        )
        await session.commit()


async def _trigger(session_factory, seeded) -> str:  # noqa: ANN001
    async with session_factory() as session:
        trigger = Trigger(
            org_id=seeded["org_id"],
            source_id=seeded["source_id"],
            name="t",
            preset_id="person_in_zone",
            config={},
        )
        session.add(trigger)
        await session.commit()
        return trigger.id


class TestFusion:
    EXPR = (
        'arming.mode == "away" and sensor_then_event("Front door", "Front Gate", 30) '
        'and recent_event("Front Gate", 30, "person_in_zone")'
    )

    async def test_standalone_rule_fires_once_on_door_then_person_while_away(
        self,
        rules_on,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        env = rules_on
        owner = await auth(seeded["owner_email"])
        _, sim = await _sensor_device(env, owner, seeded)
        await sim.heartbeat(sensors=[_sensor("Front door", False)])
        await env.client.put("/api/arming", headers=owner, json={"mode": "AWAY"})
        rule = (
            await env.client.post(
                "/api/rules",
                headers=owner,
                json={"name": "Break-in", "expression": self.EXPR, "modes": ["AWAY"]},
            )
        ).json()
        worker = rules_engine.RulesWorker(env.client._app.state.flags)  # noqa: SLF001
        trigger_id = await _trigger(session_factory, seeded)

        assert (await worker.tick())["firings"] == 0  # nothing yet
        await sim.heartbeat(sensors=[_sensor("Front door", True)])  # door opens
        assert (await worker.tick())["firings"] == 0  # no person yet
        await _make_event(session_factory, seeded, trigger_id, datetime.now(UTC), "a")
        assert (await worker.tick())["firings"] == 1
        assert (await worker.tick())["firings"] == 0  # edge triggered, not every tick

        firings = (await env.client.get("/api/rules/firings", headers=owner)).json()["items"]
        assert len(firings) == 1 and firings[0]["ruleId"] == rule["id"]
        assert firings[0]["armingMode"] == "AWAY"
        assert len(await _audit(session_factory, "rule.fired")) == 1

    async def test_outside_the_window_or_wrong_mode_does_not_fire(
        self,
        rules_on,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        env = rules_on
        owner = await auth(seeded["owner_email"])
        _, sim = await _sensor_device(env, owner, seeded)
        await sim.heartbeat(sensors=[_sensor("Front door", True)])
        await env.client.post(
            "/api/rules", headers=owner, json={"name": "r", "expression": self.EXPR}
        )
        trigger_id = await _trigger(session_factory, seeded)
        worker = rules_engine.RulesWorker(env.client._app.state.flags)  # noqa: SLF001
        # Person seen 5 minutes before the door opened: not a sequence within 30 s.
        await _make_event(
            session_factory, seeded, trigger_id, datetime.now(UTC) - timedelta(minutes=5), "old"
        )
        await env.client.put("/api/arming", headers=owner, json={"mode": "AWAY"})
        assert (await worker.tick())["firings"] == 0
        # Right sequence but home mode.
        await _make_event(session_factory, seeded, trigger_id, datetime.now(UTC), "new")
        await env.client.put("/api/arming", headers=owner, json={"mode": "HOME"})
        assert (await worker.tick())["firings"] == 0

    async def test_cooldown_limits_repeat_firings(
        self,
        rules_on,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        env = rules_on
        owner = await auth(seeded["owner_email"])
        await env.client.post(
            "/api/rules",
            headers=owner,
            json={"name": "flap", "expression": 'arming.mode == "away"', "cooldownSeconds": 600},
        )
        worker = rules_engine.RulesWorker(env.client._app.state.flags)  # noqa: SLF001
        now = datetime.now(UTC)
        await env.client.put("/api/arming", headers=owner, json={"mode": "AWAY"})
        assert (await worker.tick(now))["firings"] == 1
        await env.client.put("/api/arming", headers=owner, json={"mode": "HOME"})
        await worker.tick(now + timedelta(seconds=20))
        await env.client.put("/api/arming", headers=owner, json={"mode": "AWAY"})
        assert (await worker.tick(now + timedelta(seconds=40)))["firings"] == 0
        await env.client.put("/api/arming", headers=owner, json={"mode": "HOME"})
        await worker.tick(now + timedelta(seconds=60))
        await env.client.put("/api/arming", headers=owner, json={"mode": "AWAY"})
        assert (await worker.tick(now + timedelta(seconds=700)))["firings"] == 1

    async def test_condition_that_turns_true_during_cooldown_fires_when_it_ends(
        self,
        rules_on,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        env = rules_on
        owner = await auth(seeded["owner_email"])
        await env.client.post(
            "/api/rules",
            headers=owner,
            json={"name": "late", "expression": 'arming.mode == "away"', "cooldownSeconds": 600},
        )
        worker = rules_engine.RulesWorker(env.client._app.state.flags)  # noqa: SLF001
        now = datetime.now(UTC)
        await env.client.put("/api/arming", headers=owner, json={"mode": "AWAY"})
        assert (await worker.tick(now))["firings"] == 1
        await env.client.put("/api/arming", headers=owner, json={"mode": "HOME"})
        await worker.tick(now + timedelta(seconds=20))
        await env.client.put("/api/arming", headers=owner, json={"mode": "AWAY"})
        assert (await worker.tick(now + timedelta(seconds=40)))["firings"] == 0
        # Still true once the cooldown has passed: the pending edge fires, once.
        assert (await worker.tick(now + timedelta(seconds=700)))["firings"] == 1
        assert (await worker.tick(now + timedelta(seconds=720)))["firings"] == 0

    async def test_only_one_replica_evaluates_per_tick(
        self,
        rules_on,
        seeded: dict,
        auth,
    ) -> None:
        env = rules_on
        owner = await auth(seeded["owner_email"])
        await env.client.post("/api/rules", headers=owner, json={"name": "r", "expression": "true"})
        held: set[str] = set()

        async def lease(name: str, ttl: int) -> bool:
            if name in held:
                return False
            held.add(name)
            return True

        flags = env.client._app.state.flags  # noqa: SLF001
        first = rules_engine.RulesWorker(flags, lease=lease)
        second = rules_engine.RulesWorker(flags, lease=lease)
        assert (await first.tick())["firings"] == 1
        assert await second.tick() == {}

        async def broken(name: str, ttl: int) -> bool:
            raise ConnectionError

        assert await rules_engine.RulesWorker(flags, lease=broken).tick() == {}

    async def test_firings_list_is_keyset_paginated(
        self,
        rules_on,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        env = rules_on
        owner = await auth(seeded["owner_email"])
        rule = (
            await env.client.post(
                "/api/rules", headers=owner, json={"name": "r", "expression": "true"}
            )
        ).json()
        base = datetime.now(UTC)
        async with session_factory() as session:
            for i in range(5):
                session.add(
                    RuleFiring(
                        org_id=seeded["org_id"],
                        rule_id=rule["id"],
                        fired_at=base + timedelta(seconds=i),
                        arming_mode="HOME",
                    )
                )
            await session.commit()
        seen: list[str] = []
        cursor = None
        for _ in range(5):
            params = {"limit": 2, **({"cursor": cursor} if cursor else {})}
            page = (await env.client.get("/api/rules/firings", headers=owner, params=params)).json()
            seen += [f["id"] for f in page["items"]]
            cursor = page["nextCursor"]
            if cursor is None:
                break
        assert len(seen) == 5 and len(set(seen)) == 5


# ------------------------------------------------------------------ trigger gate


class TestTriggerGate:
    async def _gate(self, session_factory, flags, seeded, trigger_id, **kw):  # noqa: ANN001, ANN003, ANN202
        async with session_factory() as session:
            return await rules_engine.gate_event(
                session,
                flags,
                org_id=seeded["org_id"],
                trigger_id=trigger_id,
                preset_id="person_in_zone",
                camera_name="Front Gate",
                zone_names=kw.get("zones", ["Driveway"]),
                detections=kw.get("detections", [("person", 0.9)]),
                tz="UTC",
                now=datetime.now(UTC),
            )

    async def test_no_rules_or_flag_off_passes_untouched(
        self,
        env,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        flags = env.client._app.state.flags  # noqa: SLF001
        trigger_id = await _trigger(session_factory, seeded)
        assert (await self._gate(session_factory, flags, seeded, trigger_id)).allowed
        async with session_factory() as session:
            session.add(
                Rule(
                    org_id=seeded["org_id"],
                    trigger_id=trigger_id,
                    name="never",
                    expression="false",
                    modes=["HOME", "AWAY", "NIGHT"],
                )
            )
            await session.commit()
        # Flag off: the rule is ignored, behaviour is unchanged.
        result = await self._gate(session_factory, flags, seeded, trigger_id)
        assert result.allowed and result.boost == 0.0

    async def test_attached_rule_gates_and_corroborates(
        self,
        rules_on,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        env = rules_on
        owner = await auth(seeded["owner_email"])
        flags = env.client._app.state.flags  # noqa: SLF001
        trigger_id = await _trigger(session_factory, seeded)
        created = await env.client.post(
            "/api/rules",
            headers=owner,
            json={
                "name": "Away only",
                "expression": 'in_zone("Driveway") and detected("person", 0.5)',
                "modes": ["AWAY"],
                "triggerId": trigger_id,
                "confidenceBoost": 0.15,
            },
        )
        assert created.status_code == 201, created.text
        # Home: the rule's mode does not match, so the event is dropped.
        assert not (await self._gate(session_factory, flags, seeded, trigger_id)).allowed
        await env.client.put("/api/arming", headers=owner, json={"mode": "AWAY"})
        result = await self._gate(session_factory, flags, seeded, trigger_id)
        assert result.allowed and result.boost == 0.15
        # Condition fails on the content of this event.
        miss = await self._gate(session_factory, flags, seeded, trigger_id, zones=["Garage"])
        assert not miss.allowed
        # Disabling the rule restores the old behaviour.
        await env.client.patch(
            f"/api/rules/{created.json()['id']}", headers=owner, json={"enabled": False}
        )
        assert (
            await self._gate(session_factory, flags, seeded, trigger_id, zones=["Garage"])
        ).allowed

    async def test_one_broken_rule_makes_the_whole_set_pass_through(
        self,
        rules_on,
        seeded: dict,
        session_factory,  # noqa: ANN001
    ) -> None:
        env = rules_on
        trigger_id = await _trigger(session_factory, seeded)
        async with session_factory() as session:
            session.add_all(
                [
                    Rule(
                        org_id=seeded["org_id"],
                        trigger_id=trigger_id,
                        name="strict",
                        expression="false",
                        modes=["HOME", "AWAY", "NIGHT"],
                    ),
                    Rule(
                        org_id=seeded["org_id"],
                        trigger_id=trigger_id,
                        name="broken",
                        expression="__import__('os')",
                        modes=["HOME"],
                    ),
                ]
            )
            await session.commit()
        flags = env.client._app.state.flags  # noqa: SLF001
        assert (await self._gate(session_factory, flags, seeded, trigger_id)).allowed

    async def test_broken_stored_rule_does_not_silence_the_trigger(
        self,
        rules_on,
        seeded: dict,
        session_factory,  # noqa: ANN001
    ) -> None:
        env = rules_on
        trigger_id = await _trigger(session_factory, seeded)
        async with session_factory() as session:
            session.add(
                Rule(
                    org_id=seeded["org_id"],
                    trigger_id=trigger_id,
                    name="broken",
                    expression="__import__('os')",
                    modes=["HOME"],
                )
            )
            await session.commit()
        flags = env.client._app.state.flags  # noqa: SLF001
        assert (await self._gate(session_factory, flags, seeded, trigger_id)).allowed


# ------------------------------------------------------------------ standalone rule actions


async def _action_trigger(session_factory, seeded, device_id: str, cooldown: int = 0) -> str:  # noqa: ANN001
    async with session_factory() as session:
        trigger = Trigger(
            org_id=seeded["org_id"],
            source_id=seeded["source_id"],
            name="alarm",
            preset_id="person_in_zone",
            config={},
            cooldown_seconds=cooldown,
        )
        session.add(trigger)
        await session.flush()
        session.add(
            TriggerAction(
                trigger_id=trigger.id,
                type=ActionType.RELAY,
                tier=ActionTier.PHYSICAL,
                config={"deviceId": device_id, "state": True, "durationSeconds": 15},
                include_thumbnail=False,
                escalate_after_seconds=None,
            )
        )
        await session.commit()
        return trigger.id


async def _deliveries(session_factory) -> list[ActionDelivery]:  # noqa: ANN001
    async with session_factory() as session:
        return list((await session.execute(sa.select(ActionDelivery))).scalars().all())


async def _events(session_factory) -> list[Event]:  # noqa: ANN001
    async with session_factory() as session:
        return list((await session.execute(sa.select(Event))).scalars().all())


class TestStandaloneActions:
    async def _setup(self, env, seeded, auth, session_factory, monkeypatch, cooldown=0, **dev):  # noqa: ANN001, ANN003, ANN202
        monkeypatch.setenv("NOTIFICATIONS_DRY_RUN", "false")
        owner = await auth(seeded["owner_email"])
        sim = await _online_device(env, owner, seeded, **(dev or NO_CONFIRM))
        trigger_id = await _action_trigger(session_factory, seeded, sim.device_id, cooldown)
        rule = (
            await env.client.post(
                "/api/rules",
                headers=owner,
                json={
                    "name": "Away alarm",
                    "expression": 'arming.mode == "away"',
                    "cooldownSeconds": 600,
                    "actionTriggerId": trigger_id,
                },
            )
        ).json()
        assert rule["actionTriggerId"] == trigger_id
        worker = rules_engine.RulesWorker(
            env.client._app.state.flags,  # noqa: SLF001
            orchestrator=ActionOrchestrator(),
        )
        return owner, sim, trigger_id, rule, worker

    async def test_firing_runs_actions_once_and_is_audited(
        self, rules_on, seeded: dict, auth, session_factory, monkeypatch
    ) -> None:  # noqa: ANN001
        env = rules_on
        owner, sim, trigger_id, rule, worker = await self._setup(
            env, seeded, auth, session_factory, monkeypatch
        )
        await env.client.put("/api/arming", headers=owner, json={"mode": "AWAY"})
        now = datetime.now(UTC)
        assert (await worker.tick(now))["firings"] == 1
        [delivery] = await _deliveries(session_factory)
        assert delivery.status is DeliveryStatus.DELIVERED
        assert len(env.commands) == 1
        [event] = await _events(session_factory)
        assert event.trigger_id == trigger_id and event.status is EventStatus.CONFIRMED
        [fired] = await _audit(session_factory, "rule.fired")
        assert fired.metadata_json["eventId"] == event.id

        # The same event planned again, or the edge seen again, sends nothing more.
        await worker.dispatch_events([event.id])
        assert (await worker.tick(now + timedelta(seconds=15)))["firings"] == 0
        assert len(await _deliveries(session_factory)) == 1
        assert len(env.commands) == 1
        # The same instant cannot create a second event (idempotent dedup key).
        async with session_factory() as session:
            loaded = (await session.execute(sa.select(Rule))).scalar_one()
            assert await worker._action_event(session, loaded, now, "AWAY") is None  # noqa: SLF001

    async def test_rule_cooldown_blocks_a_second_run(
        self, rules_on, seeded: dict, auth, session_factory, monkeypatch
    ) -> None:  # noqa: ANN001
        env = rules_on
        owner, _, _, _, worker = await self._setup(env, seeded, auth, session_factory, monkeypatch)
        now = datetime.now(UTC)
        await env.client.put("/api/arming", headers=owner, json={"mode": "AWAY"})
        await worker.tick(now)
        await env.client.put("/api/arming", headers=owner, json={"mode": "HOME"})
        await worker.tick(now + timedelta(seconds=20))
        await env.client.put("/api/arming", headers=owner, json={"mode": "AWAY"})
        assert (await worker.tick(now + timedelta(seconds=40)))["firings"] == 0
        assert len(await _events(session_factory)) == 1
        assert len(env.commands) == 1

    async def test_trigger_cooldown_records_but_does_not_act(
        self, rules_on, seeded: dict, auth, session_factory, monkeypatch
    ) -> None:  # noqa: ANN001
        env = rules_on
        owner, _, trigger_id, _, worker = await self._setup(
            env, seeded, auth, session_factory, monkeypatch, cooldown=3600
        )
        # An ordinary detection on the trigger just alerted.
        await _make_event(session_factory, seeded, trigger_id, datetime.now(UTC), "earlier")
        await env.client.put("/api/arming", headers=owner, json={"mode": "AWAY"})
        assert (await worker.tick())["firings"] == 1
        events = await _events(session_factory)
        assert sorted(e.status.value for e in events) == ["CONFIRMED", "SUPPRESSED"]
        assert await _deliveries(session_factory) == []
        assert env.commands == []

    async def test_confirmation_is_still_required(
        self, rules_on, seeded: dict, auth, session_factory, monkeypatch
    ) -> None:  # noqa: ANN001
        env = rules_on
        owner, _, _, _, worker = await self._setup(
            env, seeded, auth, session_factory, monkeypatch, requiresConfirmation=True
        )
        await env.client.put("/api/arming", headers=owner, json={"mode": "AWAY"})
        assert (await worker.tick())["firings"] == 1
        [delivery] = await _deliveries(session_factory)
        assert delivery.status is DeliveryStatus.AWAITING_CONFIRMATION
        assert env.commands == []

    async def test_without_an_action_trigger_only_the_firing_is_recorded(
        self, rules_on, seeded: dict, auth, session_factory
    ) -> None:
        env = rules_on
        owner = await auth(seeded["owner_email"])
        await env.client.post(
            "/api/rules", headers=owner, json={"name": "r", "expression": 'arming.mode == "away"'}
        )
        worker = rules_engine.RulesWorker(
            env.client._app.state.flags,  # noqa: SLF001
            orchestrator=ActionOrchestrator(),
        )
        await env.client.put("/api/arming", headers=owner, json={"mode": "AWAY"})
        assert (await worker.tick())["firings"] == 1
        assert await _events(session_factory) == []

    async def test_action_trigger_is_org_scoped_and_not_combined_with_a_gate(
        self, rules_on, seeded: dict, auth, session_factory
    ) -> None:
        env = rules_on
        owner = await auth(seeded["owner_email"])
        body = {"name": "r", "expression": "true"}
        missing = await env.client.post(
            "/api/rules", headers=owner, json={**body, "actionTriggerId": "trg_nope"}
        )
        assert missing.status_code == 400
        trigger_id = await _trigger(session_factory, seeded)
        both = await env.client.post(
            "/api/rules",
            headers=owner,
            json={**body, "triggerId": trigger_id, "actionTriggerId": trigger_id},
        )
        assert both.status_code == 400


class TestWorkerLease:
    async def test_lease_is_released_after_each_tick_and_ttl_is_below_the_tick(
        self, rules_on
    ) -> None:
        assert rules_engine.WORKER_LEASE_TTL_SECONDS < rules_engine.WORKER_TICK_SECONDS
        held: dict[str, int] = {}

        async def lease(name: str, ttl: int) -> bool:
            if name in held:
                return False
            held[name] = ttl
            return True

        async def release(name: str) -> None:
            held.pop(name, None)

        worker = rules_engine.RulesWorker(
            rules_on.client._app.state.flags,  # noqa: SLF001
            lease=lease,
            release=release,
        )
        assert await worker.tick() is not None and held == {}
        assert held == {}

    async def test_lease_is_released_even_when_the_tick_fails(self, rules_on, monkeypatch) -> None:  # noqa: ANN001
        held = {"rules-evaluator"}

        async def lease(name: str, ttl: int) -> bool:
            held.add(name)
            return True

        async def release(name: str) -> None:
            held.discard(name)

        worker = rules_engine.RulesWorker(
            rules_on.client._app.state.flags,  # noqa: SLF001
            lease=lease,
            release=release,
        )

        async def boom(now):  # noqa: ANN001, ANN202
            raise RuntimeError

        monkeypatch.setattr(worker, "_tick", boom)
        with pytest.raises(RuntimeError):
            await worker.tick()
        assert held == set()


class TestLeaseRenewal:
    async def test_long_tick_renews_between_orgs_and_stops_when_lost(
        self, rules_on, seeded: dict, auth, session_factory
    ) -> None:
        calls: list[tuple[str, int]] = []
        alive = {"ok": True}

        async def lease(name: str, ttl: int) -> bool:
            return True

        async def renew(name: str, ttl: int) -> bool:
            calls.append((name, ttl))
            return alive["ok"]

        worker = rules_engine.RulesWorker(
            rules_on.client._app.state.flags,  # noqa: SLF001
            lease=lease,
            renew=renew,
        )
        owner = await auth(seeded["owner_email"])
        await rules_on.client.post(
            "/api/rules", headers=owner, json={"name": "r", "expression": "true"}
        )
        await worker.tick()
        assert calls == [("rules-evaluator", rules_engine.WORKER_LEASE_TTL_SECONDS)]
        alive["ok"] = False
        assert (await worker.tick())["firings"] == 0

    async def test_heartbeat_renews_during_slow_work_and_flags_loss(
        self, rules_on, seeded: dict, auth, session_factory, monkeypatch
    ) -> None:
        import asyncio

        calls: list[int] = []
        alive = {"ok": True}

        async def lease(name: str, ttl: int) -> bool:
            return True

        async def renew(name: str, ttl: int) -> bool:
            calls.append(ttl)
            return alive["ok"]

        worker = rules_engine.RulesWorker(
            rules_on.client._app.state.flags,  # noqa: SLF001
            lease=lease,
            renew=renew,
        )
        worker.heartbeat_seconds = 0.01

        async def slow_tick(now):  # noqa: ANN001, ANN202
            await asyncio.sleep(0.1)
            return {"lost": int(worker._lease_lost)}  # noqa: SLF001

        monkeypatch.setattr(worker, "_tick", slow_tick)
        assert (await worker.tick()) == {"lost": 0}
        assert len(calls) >= 3
        alive["ok"] = False
        assert (await worker.tick()) == {"lost": 1}

    async def test_dispatch_stops_when_lease_is_lost(self) -> None:
        planned: list[str] = []

        class Orchestrator:
            async def plan_deliveries(self, session, event_id):  # noqa: ANN001, ANN201
                planned.append(event_id)

            async def execute_pending(self, session, event_id):  # noqa: ANN001, ANN201
                return None

        async def renew(name: str, ttl: int) -> bool:
            return False

        async def lease(name: str, ttl: int) -> bool:
            return True

        worker = rules_engine.RulesWorker(
            None, lease=lease, renew=renew, orchestrator=Orchestrator()  # type: ignore[arg-type]
        )
        await worker.dispatch_events(["e1", "e2"])
        assert planned == []

    async def test_owner_token_lease_cannot_be_released_or_renewed_by_a_stale_holder(self) -> None:
        from app.services.leases import InMemoryLease

        lease = InMemoryLease()
        first = await lease.acquire("rules-evaluator", 10)
        assert first is not None
        assert await lease.acquire("rules-evaluator", 10) is None
        assert await lease.renew("rules-evaluator", first, 10)
        # The first holder's lease lapses and a second replica takes over.
        lease._held["rules-evaluator"] = (first, 0.0)  # noqa: SLF001
        second = await lease.acquire("rules-evaluator", 10)
        assert second is not None and second != first
        assert not await lease.renew("rules-evaluator", first, 10)
        await lease.release("rules-evaluator", first)  # stale token, must not delete
        assert await lease.acquire("rules-evaluator", 10) is None
        await lease.release("rules-evaluator", second)
        assert await lease.acquire("rules-evaluator", 10) is not None

    async def test_redis_lease_uses_token_compare_scripts(self) -> None:
        from app.services.leases import RedisLease

        class Client:
            def __init__(self) -> None:
                self.evals: list[tuple] = []

            async def eval(self, script, numkeys, *args):  # noqa: ANN001, ANN002, ANN202
                self.evals.append((script, args))
                return 1

        client = Client()
        lease = RedisLease(client)
        await lease.release("n", "tok")
        assert await lease.renew("n", "tok", 10)
        assert "'get', KEYS[1]) == ARGV[1]" in client.evals[0][0]
        assert client.evals[0][1] == ("vp:lease:n", "tok")
        assert client.evals[1][1] == ("vp:lease:n", "tok", "10")


class TestDebounceKeepsFinalState:
    async def test_last_history_row_matches_the_sensor_after_a_flap(
        self, rules_on, seeded: dict, auth, session_factory, monkeypatch
    ) -> None:  # noqa: ANN001
        monkeypatch.setattr(rules_engine, "SENSOR_HISTORY_MIN_GAP_SECONDS", 5)
        env = rules_on
        owner = await auth(seeded["owner_email"])
        device, sim = await _sensor_device(env, owner, seeded)
        await sim.heartbeat(sensors=[_sensor("Door", False)])
        await sim.heartbeat(sensors=[_sensor("Door", True)])
        await sim.heartbeat(sensors=[_sensor("Door", False)])  # inside the gap
        async with session_factory() as session:
            sensor = (await session.execute(sa.select(SensorInput))).scalar_one()
            rows = (
                (await session.execute(sa.select(SensorHistory).order_by(SensorHistory.at.desc())))
                .scalars()
                .all()
            )
        assert sensor.active is False
        assert rows[0].active is False
        assert len(rows) <= 2
