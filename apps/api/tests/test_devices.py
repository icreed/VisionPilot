"""Device platform: routes, provisioning, signed command flow, safety gating, presence."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from visionpilot_core.actions.relay import set_relay_dispatcher
from visionpilot_core.crypto import decrypt_secret
from visionpilot_core.devices import protocol, topics
from visionpilot_core.devices.adapters import HttpRequest, HttpResponse, UnsafeTarget
from visionpilot_core.enums import (
    ActionTier,
    ActionType,
    CommandStatus,
    DeliveryStatus,
    DeviceStatus,
    EventStatus,
    PipelineStage,
)

from app.models import (
    ActionDelivery,
    AuditLog,
    Device,
    DeviceCommand,
    DeviceStateLog,
    Event,
    Trigger,
    TriggerAction,
)
from app.services.devices import DeviceService, get_device_state, mosquitto_password_hash
from app.services.flags import ensure_defaults
from app.services.mosquitto_export import render_acl, render_passwd
from app.services.mqtt import FakeTransport, Published
from app.services.orchestrator import ActionOrchestrator
from app.services.safefetch import ResponseTooLarge, safe_request

# ------------------------------------------------------------------ harness

NO_CONFIRM = {"requiresConfirmation": False, "acknowledgeConfirmationOptOut": True}


class SimulatedDevice:
    """Plays the firmware: verifies commands the way the device does and replies signed."""

    def __init__(self, transport: FakeTransport, org_id: str, device_id: str, key: bytes) -> None:
        self.transport = transport
        self.org_id = org_id
        self.device_id = device_id
        self.key = key
        self.nonces = protocol.NonceWindow()
        self.acks: dict[str, protocol.AckMessage] = {}
        self.relay_on = False
        self.actuations = 0
        self.reports = 0
        self.last_report: protocol.StateReport | None = None
        #: ack | silent | reject | wrong_state
        self.behaviour = "ack"
        self.rejections: list[protocol.Rejection] = []
        transport.hooks.append(self._on_publish)

    def topic(self, leaf: str) -> str:
        return topics.topic(self.org_id, self.device_id, leaf)

    async def _on_publish(self, message: Published) -> None:
        if message.topic != self.topic(topics.CMD):
            return
        envelope = protocol.parse_command(message.payload)
        assert envelope is not None
        if envelope.command_id in self.acks:
            # Idempotent: repeat the earlier ack, never actuate again.
            await self._send(self.acks[envelope.command_id])
            return
        rejection = protocol.verify_command(
            self.key, envelope, expected_device_id=self.device_id, nonces=self.nonces
        )
        if rejection is not None:
            self.rejections.append(rejection)
            return
        if self.behaviour == "silent":
            return
        params = protocol.command_params(envelope)
        accepted = self.behaviour != "reject"
        if accepted:
            self.relay_on = params.state
            self.actuations += 1
        reported = (not params.state) if self.behaviour == "wrong_state" else self.relay_on
        ack = protocol.build_ack(
            self.key,
            device_id=self.device_id,
            command_id=envelope.command_id,
            accepted=accepted,
            state=reported,
            reason=None if accepted else "rate_limited",
        )
        self.acks[envelope.command_id] = ack
        await self._send(ack)

    async def _send(self, ack: protocol.AckMessage) -> None:
        await self.transport.inject(self.topic(topics.ACK), ack.model_dump_json().encode())

    async def heartbeat(self, **extra) -> None:  # noqa: ANN003
        # Each report carries a later second, as a real device clock would between reports.
        self.reports += 1
        report = protocol.build_state_report(
            self.key,
            device_id=self.device_id,
            relay_on=self.relay_on,
            now=datetime.now(UTC) + timedelta(seconds=self.reports),
            **extra,
        )
        self.last_report = report
        await self.transport.inject(self.topic(topics.HEARTBEAT), report.model_dump_json().encode())


class Env:
    def __init__(self, client: AsyncClient, transport: FakeTransport, service: DeviceService):
        self.client = client
        self.transport = transport
        self.service = service

    @property
    def commands(self) -> list[Published]:
        return [m for m in self.transport.published if m.topic.endswith("/cmd")]


class FakeHttp:
    def __init__(self) -> None:
        self.requests: list[HttpRequest] = []
        self.response = HttpResponse(200, b"{}")
        self.blocked = False

    async def __call__(self, request: HttpRequest) -> HttpResponse:
        if self.blocked:
            raise UnsafeTarget("blocked")
        self.requests.append(request)
        return self.response


@pytest.fixture
async def env(client: AsyncClient, session_factory):  # noqa: ANN001, ANN201
    app = client._app  # type: ignore[attr-defined]
    async with session_factory() as session:
        await ensure_defaults(session)
        await session.execute(
            sa.text(
                "UPDATE feature_flags SET enabled = 1 "
                "WHERE key IN ('feature.devices', 'feature.relay_actions')"
            )
        )
        await session.commit()
    app.state.flags.invalidate()
    transport = FakeTransport()
    http = FakeHttp()
    service = DeviceService(
        transport, app.state.flags, http_sender=http, ack_timeout=0.4, command_ttl=30
    )
    app.state.devices = service
    set_relay_dispatcher(service)
    e = Env(client, transport, service)
    e.http = http  # type: ignore[attr-defined]
    yield e
    set_relay_dispatcher(None)


async def _create(env: Env, headers: dict, name: str = "Siren", **overrides) -> dict:  # noqa: ANN003
    body = {"name": name, "failSafeState": False, "maxOnSeconds": 60, **overrides}
    response = await env.client.post("/api/devices", headers=headers, json=body)
    assert response.status_code == 201, response.text
    return response.json()


async def _provision(env: Env, headers: dict, device: dict, seeded: dict) -> SimulatedDevice:
    token = (
        await env.client.post(f"/api/devices/{device['id']}/provision", headers=headers)
    ).json()["token"]
    claimed = await env.client.post("/api/devices/claim", json={"token": token})
    assert claimed.status_code == 200, claimed.text
    creds = claimed.json()
    sim = SimulatedDevice(
        env.transport, seeded["org_id"], device["id"], bytes.fromhex(creds["signingKey"])
    )
    sim.creds = creds  # type: ignore[attr-defined]
    return sim


async def _online_device(env: Env, headers: dict, seeded: dict, **overrides) -> SimulatedDevice:  # noqa: ANN003
    device = await _create(env, headers, **overrides)
    sim = await _provision(env, headers, device, seeded)
    await sim.heartbeat()
    return sim


# ------------------------------------------------------------------ flag and isolation


class TestFlagAndIsolation:
    async def test_routes_are_404_while_the_flag_is_off(
        self, client: AsyncClient, seeded: dict, auth
    ) -> None:
        headers = await auth(seeded["owner_email"])
        assert (await client.get("/api/devices", headers=headers)).status_code == 404

    async def test_members_read_but_cannot_write(self, env: Env, seeded: dict, auth) -> None:
        member = await auth(seeded["member_email"])
        assert (await env.client.get("/api/devices", headers=member)).status_code == 200
        response = await env.client.post("/api/devices", headers=member, json={"name": "x"})
        assert response.status_code == 403

    async def test_other_org_cannot_see_or_touch_a_device(
        self, env: Env, seeded: dict, auth
    ) -> None:
        owner = await auth(seeded["owner_email"])
        intruder = await auth(seeded["intruder_email"])
        device = await _create(env, owner)
        for method, path in (
            ("GET", ""),
            ("POST", "/provision"),
            ("POST", "/rotate-credentials"),
            ("POST", "/revoke"),
            ("GET", "/commands"),
            ("GET", "/states"),
        ):
            response = await env.client.request(
                method, f"/api/devices/{device['id']}{path}", headers=intruder
            )
            assert response.status_code == 404, (method, path)
        listing = await env.client.get("/api/devices", headers=intruder)
        assert listing.json()["items"] == []

    async def test_list_is_keyset_paginated(self, env: Env, seeded: dict, auth) -> None:
        owner = await auth(seeded["owner_email"])
        for i in range(5):
            await _create(env, owner, name=f"d{i}")
        seen: list[str] = []
        cursor = None
        for _ in range(5):
            params = {"limit": 2, **({"cursor": cursor} if cursor else {})}
            page = (await env.client.get("/api/devices", headers=owner, params=params)).json()
            seen += [d["id"] for d in page["items"]]
            cursor = page["nextCursor"]
            if cursor is None:
                break
        assert len(seen) == 5 and len(set(seen)) == 5
        bad = await env.client.get("/api/devices", headers=owner, params={"cursor": "x.y"})
        assert bad.status_code == 400


# ------------------------------------------------------------------ provisioning


class TestProvisioning:
    async def test_new_own_device_is_unprovisioned_with_a_cmd_topic(
        self, env: Env, seeded: dict, auth
    ) -> None:
        owner = await auth(seeded["owner_email"])
        device = await _create(env, owner)
        assert device["status"] == "UNPROVISIONED"
        assert device["address"] == f"vp/{seeded['org_id']}/{device['id']}/cmd"
        assert device["trustTier"] == "own"
        assert "dry contact" in device["notice"]
        assert device["hasCredentials"] is False

    async def test_token_is_one_time_and_credentials_are_stored_hashed(
        self, env: Env, seeded: dict, auth, session_factory
    ) -> None:
        owner = await auth(seeded["owner_email"])
        device = await _create(env, owner)
        token = (
            await env.client.post(f"/api/devices/{device['id']}/provision", headers=owner)
        ).json()["token"]

        first = await env.client.post("/api/devices/claim", json={"token": token})
        assert first.status_code == 200
        creds = first.json()
        assert creds["mqttUsername"] == device["id"]
        assert creds["commandTopic"] == device["address"]
        second = await env.client.post("/api/devices/claim", json={"token": token})
        assert second.status_code == 404

        async with session_factory() as session:
            row = (
                await session.execute(sa.select(Device).where(Device.id == device["id"]))
            ).scalar_one()
        assert row.mqtt_password_hash.startswith("$7$101$")
        assert creds["mqttPassword"] not in row.mqtt_password_hash
        assert creds["signingKey"] not in row.signing_key_encrypted
        assert decrypt_secret(row.signing_key_encrypted) == creds["signingKey"]
        assert row.provisioning_token_hash is None
        # Nothing secret comes back from the read endpoints.
        shown = (await env.client.get(f"/api/devices/{device['id']}", headers=owner)).text
        assert creds["mqttPassword"] not in shown and creds["signingKey"] not in shown

    async def test_unknown_expired_and_garbage_tokens_get_the_same_answer(
        self, env: Env, seeded: dict, auth, session_factory
    ) -> None:
        owner = await auth(seeded["owner_email"])
        device = await _create(env, owner)
        token = (
            await env.client.post(f"/api/devices/{device['id']}/provision", headers=owner)
        ).json()["token"]
        async with session_factory() as session:
            await session.execute(
                sa.update(Device)
                .where(Device.id == device["id"])
                .values(provisioning_expires_at=datetime.now(UTC) - timedelta(seconds=1))
            )
            await session.commit()
        responses = [
            await env.client.post("/api/devices/claim", json={"token": t})
            for t in (token, "vpt_" + "x" * 40)
        ]
        assert {r.status_code for r in responses} == {404}
        assert len({r.text for r in responses}) == 1

    async def test_first_signed_heartbeat_activates_the_device(
        self, env: Env, seeded: dict, auth, session_factory
    ) -> None:
        owner = await auth(seeded["owner_email"])
        device = await _create(env, owner)
        sim = await _provision(env, owner, device, seeded)
        assert (await env.client.get(f"/api/devices/{device['id']}", headers=owner)).json()[
            "status"
        ] == "UNPROVISIONED"
        await sim.heartbeat(firmware_version="1.0.3", power_w=2.5)
        shown = (await env.client.get(f"/api/devices/{device['id']}", headers=owner)).json()
        assert shown["status"] == "ONLINE"
        assert shown["firmwareVersion"] == "1.0.3"
        assert shown["lastPowerW"] == 2.5
        async with session_factory() as session:
            audited = (
                (
                    await session.execute(
                        sa.select(AuditLog.action).where(AuditLog.target_id == device["id"])
                    )
                )
                .scalars()
                .all()
            )
        assert "device.activated" in audited

    async def test_forged_and_misrouted_reports_are_ignored(
        self, env: Env, seeded: dict, auth
    ) -> None:
        owner = await auth(seeded["owner_email"])
        device = await _create(env, owner)
        sim = await _provision(env, owner, device, seeded)
        good = protocol.build_state_report(sim.key, device_id=device["id"], relay_on=False)
        forged = good.model_copy(update={"relay_on": True})
        wrong_key = protocol.build_state_report(bytes(32), device_id=device["id"], relay_on=False)
        for payload in (forged, wrong_key):
            await env.transport.inject(sim.topic("hb"), payload.model_dump_json().encode())
        await env.transport.inject(sim.topic("hb"), b"not json")
        # Right device id, wrong org segment: must not resolve to this device.
        await env.transport.inject(
            topics.topic(seeded["other_org_id"], device["id"], "hb"),
            good.model_dump_json().encode(),
        )
        status = (await env.client.get(f"/api/devices/{device['id']}", headers=owner)).json()
        assert status["status"] == "UNPROVISIONED"

    async def test_rotation_invalidates_the_old_key(self, env: Env, seeded: dict, auth) -> None:
        owner = await auth(seeded["owner_email"])
        sim = await _online_device(env, owner, seeded)
        rotated = await env.client.post(
            f"/api/devices/{sim.device_id}/rotate-credentials", headers=owner
        )
        assert rotated.status_code == 200
        new_key = bytes.fromhex(rotated.json()["signingKey"])
        assert new_key != sim.key
        await sim.heartbeat()  # signed with the old key
        status = (await env.client.get(f"/api/devices/{sim.device_id}", headers=owner)).json()
        assert status["status"] == "OFFLINE"
        sim.key = new_key
        await sim.heartbeat()
        status = (await env.client.get(f"/api/devices/{sim.device_id}", headers=owner)).json()
        assert status["status"] == "ONLINE"

    async def test_revoke_wipes_credentials_and_fails_commands(
        self, env: Env, seeded: dict, auth, session_factory
    ) -> None:
        owner = await auth(seeded["owner_email"])
        sim = await _online_device(env, owner, seeded)
        sim.behaviour = "silent"
        task = asyncio.create_task(
            env.service.dispatch(
                org_id=seeded["org_id"],
                device_id=sim.device_id,
                state=True,
                duration_s=10,
                command_id="cmd_revoke_test_1",
                event_id=None,
            )
        )
        await asyncio.sleep(0.1)
        assert (
            await env.client.post(f"/api/devices/{sim.device_id}/revoke", headers=owner)
        ).status_code == 200
        outcome = await task
        assert not outcome.ok and not outcome.retryable
        async with session_factory() as session:
            row = (
                await session.execute(sa.select(Device).where(Device.id == sim.device_id))
            ).scalar_one()
        assert row.status is DeviceStatus.REVOKED
        assert row.mqtt_password_hash is None and row.signing_key_encrypted is None
        await sim.heartbeat()  # ignored: revoked
        again = await env.service.dispatch(
            org_id=seeded["org_id"],
            device_id=sim.device_id,
            state=True,
            duration_s=10,
            command_id="cmd_revoke_test_2",
            event_id=None,
        )
        assert not again.ok and "revoked" in (again.error or "").lower()
        token = await env.client.post(f"/api/devices/{sim.device_id}/provision", headers=owner)
        assert token.status_code == 400


# ------------------------------------------------------------------ command flow


class TestCommandFlow:
    async def test_manual_command_is_signed_acked_and_audited(
        self, env: Env, seeded: dict, auth, session_factory
    ) -> None:
        owner = await auth(seeded["owner_email"])
        sim = await _online_device(env, owner, seeded)
        response = await env.client.post(
            f"/api/devices/{sim.device_id}/test",
            headers=owner,
            json={"state": True, "durationSeconds": 20},
        )
        body = response.json()
        assert response.status_code == 200 and body["ok"] is True
        assert body["command"]["status"] == "ACKED"
        assert sim.relay_on and sim.actuations == 1

        [published] = env.commands
        assert published.topic == f"vp/{seeded['org_id']}/{sim.device_id}/cmd"
        assert published.qos == 1
        envelope = protocol.parse_command(published.payload)
        assert envelope is not None
        assert protocol.verify_command(sim.key, envelope, expected_device_id=sim.device_id) is None
        assert envelope.params == {"state": True, "duration_s": 20}

        async with session_factory() as session:
            actions = (await session.execute(sa.select(AuditLog.action))).scalars().all()
        assert "device.test_command" in actions

        history = (
            await env.client.get(f"/api/devices/{sim.device_id}/commands", headers=owner)
        ).json()
        assert [c["status"] for c in history["items"]] == ["ACKED"]

    async def test_duration_is_capped_by_the_device_maximum(
        self, env: Env, seeded: dict, auth
    ) -> None:
        owner = await auth(seeded["owner_email"])
        sim = await _online_device(env, owner, seeded, maxOnSeconds=45)
        await env.client.post(
            f"/api/devices/{sim.device_id}/test",
            headers=owner,
            json={"state": True, "durationSeconds": 900},
        )
        envelope = protocol.parse_command(env.commands[0].payload)
        assert envelope is not None and envelope.params["duration_s"] == 45

    async def test_on_without_duration_is_refused(self, env: Env, seeded: dict, auth) -> None:
        owner = await auth(seeded["owner_email"])
        sim = await _online_device(env, owner, seeded)
        body = (
            await env.client.post(
                f"/api/devices/{sim.device_id}/test", headers=owner, json={"state": True}
            )
        ).json()
        assert body["ok"] is False and "duration" in body["error"]
        assert env.commands == []

    async def test_offline_and_unactivated_devices_fail_without_queueing(
        self, env: Env, seeded: dict, auth
    ) -> None:
        owner = await auth(seeded["owner_email"])
        device = await _create(env, owner)  # never activated
        body = (
            await env.client.post(
                f"/api/devices/{device['id']}/test",
                headers=owner,
                json={"state": True, "durationSeconds": 5},
            )
        ).json()
        assert body["ok"] is False
        assert body["command"]["status"] == "FAILED"
        assert env.commands == []

    async def test_no_ack_expires_the_command_and_a_retry_reuses_the_command_id(
        self, env: Env, seeded: dict, auth, session_factory
    ) -> None:
        owner = await auth(seeded["owner_email"])
        sim = await _online_device(env, owner, seeded)
        sim.behaviour = "silent"
        kwargs = {
            "org_id": seeded["org_id"],
            "device_id": sim.device_id,
            "state": True,
            "duration_s": 10,
            "command_id": "cmd_timeout_retry_1",
            "event_id": None,
        }
        first = await env.service.dispatch(**kwargs)
        assert not first.ok and first.retryable
        async with session_factory() as session:
            row = (await session.execute(sa.select(DeviceCommand))).scalar_one()
        assert row.status is CommandStatus.EXPIRED

        sim.behaviour = "ack"
        second = await env.service.dispatch(**kwargs)
        assert second.ok
        assert sim.actuations == 1
        envelopes = [protocol.parse_command(m.payload) for m in env.commands]
        assert len(envelopes) == 2
        assert envelopes[0].command_id == envelopes[1].command_id  # type: ignore[union-attr]
        assert envelopes[0].nonce != envelopes[1].nonce  # type: ignore[union-attr]
        async with session_factory() as session:
            row = (await session.execute(sa.select(DeviceCommand))).scalar_one()
        assert row.attempts == 2 and row.status is CommandStatus.ACKED

    async def test_repeated_command_id_returns_the_earlier_result_without_publishing(
        self, env: Env, seeded: dict, auth
    ) -> None:
        owner = await auth(seeded["owner_email"])
        sim = await _online_device(env, owner, seeded)
        kwargs = {
            "org_id": seeded["org_id"],
            "device_id": sim.device_id,
            "state": True,
            "duration_s": 10,
            "command_id": "cmd_idempotent_1",
            "event_id": None,
        }
        assert (await env.service.dispatch(**kwargs)).ok
        assert (await env.service.dispatch(**kwargs)).ok
        assert len(env.commands) == 1 and sim.actuations == 1

    async def test_rejection_is_permanent(self, env: Env, seeded: dict, auth) -> None:
        owner = await auth(seeded["owner_email"])
        sim = await _online_device(env, owner, seeded)
        sim.behaviour = "reject"
        outcome = await env.service.dispatch(
            org_id=seeded["org_id"],
            device_id=sim.device_id,
            state=True,
            duration_s=10,
            command_id="cmd_rejected_1",
            event_id=None,
        )
        assert not outcome.ok and not outcome.retryable
        assert "rate_limited" in (outcome.error or "")

    async def test_mismatched_reported_state_is_a_failure(
        self, env: Env, seeded: dict, auth
    ) -> None:
        owner = await auth(seeded["owner_email"])
        sim = await _online_device(env, owner, seeded)
        sim.behaviour = "wrong_state"
        outcome = await env.service.dispatch(
            org_id=seeded["org_id"],
            device_id=sim.device_id,
            state=True,
            duration_s=10,
            command_id="cmd_mismatch_1",
            event_id=None,
        )
        assert not outcome.ok and not outcome.retryable
        assert "does not match" in (outcome.error or "")

    async def test_forged_ack_is_ignored(self, env: Env, seeded: dict, auth) -> None:
        owner = await auth(seeded["owner_email"])
        sim = await _online_device(env, owner, seeded)
        sim.behaviour = "silent"

        async def forge() -> None:
            await asyncio.sleep(0.1)
            ack = protocol.build_ack(
                bytes(32),
                device_id=sim.device_id,
                command_id="cmd_forged_ack_1",
                accepted=True,
                state=True,
            )
            await env.transport.inject(sim.topic("ack"), ack.model_dump_json().encode())

        forger = asyncio.create_task(forge())
        outcome = await env.service.dispatch(
            org_id=seeded["org_id"],
            device_id=sim.device_id,
            state=True,
            duration_s=10,
            command_id="cmd_forged_ack_1",
            event_id=None,
        )
        await forger
        assert not outcome.ok and outcome.retryable

    async def test_kill_switch_blocks_on_but_never_off(
        self, env: Env, seeded: dict, auth, session_factory
    ) -> None:
        owner = await auth(seeded["owner_email"])
        sim = await _online_device(env, owner, seeded)
        async with session_factory() as session:
            await session.execute(
                sa.text("UPDATE feature_flags SET enabled = 0 WHERE key = 'kill.relay_commands'")
            )
            await session.commit()
        env.service.flags.invalidate()
        base = {
            "org_id": seeded["org_id"],
            "device_id": sim.device_id,
            "duration_s": 10,
            "event_id": None,
        }
        blocked = await env.service.dispatch(state=True, command_id="cmd_killed_on_1", **base)
        assert not blocked.ok and not blocked.retryable and env.commands == []
        off = await env.service.dispatch(state=False, command_id="cmd_killed_off_1", **base)
        assert off.ok

    async def test_kill_switch_applies_without_waiting_for_the_cache(
        self, env: Env, seeded: dict, auth, session_factory
    ) -> None:
        owner = await auth(seeded["owner_email"])
        sim = await _online_device(env, owner, seeded)
        # Warm the per-process snapshot, then flip the switch from "another replica".
        async with session_factory() as session:
            assert await env.service.relay_commands_allowed(session, seeded["org_id"])
            await session.execute(
                sa.text("UPDATE feature_flags SET enabled = 0 WHERE key = 'kill.relay_commands'")
            )
            await session.commit()
        outcome = await env.service.dispatch(
            org_id=seeded["org_id"],
            device_id=sim.device_id,
            state=True,
            duration_s=10,
            command_id="cmd_killed_fresh_1",
            event_id=None,
        )
        assert not outcome.ok and env.commands == []

    async def test_feature_flag_off_blocks_relay_commands(
        self, env: Env, seeded: dict, auth, session_factory
    ) -> None:
        owner = await auth(seeded["owner_email"])
        sim = await _online_device(env, owner, seeded)
        async with session_factory() as session:
            await session.execute(
                sa.text("UPDATE feature_flags SET enabled = 0 WHERE key = 'feature.relay_actions'")
            )
            await session.commit()
        env.service.flags.invalidate()
        outcome = await env.service.dispatch(
            org_id=seeded["org_id"],
            device_id=sim.device_id,
            state=True,
            duration_s=10,
            command_id="cmd_flag_off_1",
            event_id=None,
        )
        assert not outcome.ok and env.commands == []

    async def test_no_broker_fails_cleanly(self, env: Env, seeded: dict, auth) -> None:
        owner = await auth(seeded["owner_email"])
        sim = await _online_device(env, owner, seeded)
        env.transport.connected = False
        outcome = await env.service.dispatch(
            org_id=seeded["org_id"],
            device_id=sim.device_id,
            state=True,
            duration_s=10,
            command_id="cmd_nobroker_1",
            event_id=None,
        )
        assert not outcome.ok and outcome.retryable

    async def test_unsafe_device_cannot_receive_an_on_command(
        self, env: Env, seeded: dict, auth
    ) -> None:
        owner = await auth(seeded["owner_email"])
        device = await _create(env, owner, failSafeState=None)
        sim = await _provision(env, owner, device, seeded)
        await sim.heartbeat()
        outcome = await env.service.dispatch(
            org_id=seeded["org_id"],
            device_id=device["id"],
            state=True,
            duration_s=10,
            command_id="cmd_nofailsafe_1",
            event_id=None,
        )
        assert not outcome.ok and "fail-safe" in (outcome.error or "")
        assert env.commands == []


# ------------------------------------------------------------------ presence


class TestPresence:
    async def test_heartbeat_updates_state_in_place_and_history_only_on_change(
        self, env: Env, seeded: dict, auth, session_factory
    ) -> None:
        owner = await auth(seeded["owner_email"])
        sim = await _online_device(env, owner, seeded)
        for _ in range(4):
            await sim.heartbeat()
        sim.relay_on = True
        await sim.heartbeat()
        await sim.heartbeat()
        async with session_factory() as session:
            states = (
                (await session.execute(sa.select(DeviceStateLog).order_by(DeviceStateLog.at)))
                .scalars()
                .all()
            )
        # Activation, then the off to on change. Repeated identical reports add nothing.
        assert [s.reported_state for s in states] == [False, True]
        listing = (
            await env.client.get(f"/api/devices/{sim.device_id}/states", headers=owner)
        ).json()
        assert len(listing["items"]) == 2

    async def test_last_will_marks_offline_and_fails_pending_commands(
        self, env: Env, seeded: dict, auth, session_factory
    ) -> None:
        owner = await auth(seeded["owner_email"])
        sim = await _online_device(env, owner, seeded)
        sim.behaviour = "silent"
        task = asyncio.create_task(
            env.service.dispatch(
                org_id=seeded["org_id"],
                device_id=sim.device_id,
                state=True,
                duration_s=10,
                command_id="cmd_lwt_pending_1",
                event_id=None,
            )
        )
        await asyncio.sleep(0.1)
        await env.transport.inject(sim.topic("lwt"), b"offline")
        outcome = await task
        assert not outcome.ok and not outcome.retryable
        status = (await env.client.get(f"/api/devices/{sim.device_id}", headers=owner)).json()
        assert status["status"] == "OFFLINE"
        async with session_factory() as session:
            actions = (await session.execute(sa.select(AuditLog.action))).scalars().all()
        assert "device.offline" in actions

    async def test_missed_heartbeats_sweep(
        self, env: Env, seeded: dict, auth, session_factory
    ) -> None:
        owner = await auth(seeded["owner_email"])
        fresh = await _online_device(env, owner, seeded, name="fresh")
        stale = await _online_device(env, owner, seeded, name="stale")
        async with session_factory() as session:
            await session.execute(
                sa.update(Device)
                .where(Device.id == stale.device_id)
                .values(last_seen_at=datetime.now(UTC) - timedelta(seconds=60 * 3 + 30))
            )
            await session.commit()
        assert await env.service.mark_stale_devices() == 1
        async with session_factory() as session:
            rows = {
                d.id: d.status for d in (await session.execute(sa.select(Device))).scalars().all()
            }
        assert rows[stale.device_id] is DeviceStatus.OFFLINE
        assert rows[fresh.device_id] is DeviceStatus.ONLINE
        # Coming back online is reported by the next signed heartbeat.
        await stale.heartbeat()
        status = (await env.client.get(f"/api/devices/{stale.device_id}", headers=owner)).json()
        assert status["status"] == "ONLINE"

    async def test_state_helper_for_trigger_conditions(
        self, env: Env, seeded: dict, auth, session_factory
    ) -> None:
        owner = await auth(seeded["owner_email"])
        sim = await _online_device(env, owner, seeded)
        async with session_factory() as session:
            view = await get_device_state(session, seeded["org_id"], sim.device_id)
            assert view is not None and view.online and view.on is False
            assert await get_device_state(session, seeded["other_org_id"], sim.device_id) is None


# ------------------------------------------------------------------ trigger actions


async def _trigger(env: Env, owner: dict, seeded: dict) -> str:
    created = await env.client.post(
        "/api/triggers",
        headers=owner,
        json={
            "sourceId": seeded["source_id"],
            "name": "Intrusion",
            "presetId": "person_in_zone",
            "zoneIds": [],
        },
    )
    return created.json()["id"]


class TestRelayTriggerActions:
    async def test_physical_action_needs_a_fail_safe_state(
        self, env: Env, seeded: dict, auth
    ) -> None:
        owner = await auth(seeded["owner_email"])
        trigger_id = await _trigger(env, owner, seeded)
        undecided = await _create(env, owner, name="undecided", failSafeState=None)
        refused = await env.client.post(
            f"/api/triggers/{trigger_id}/actions",
            headers=owner,
            json={"type": "RELAY", "config": {"deviceId": undecided["id"], "durationSeconds": 5}},
        )
        assert refused.status_code == 400
        assert "fail-safe" in refused.json()["detail"]

        # Choosing a fail-safe state is what unlocks it.
        await env.client.patch(
            f"/api/devices/{undecided['id']}", headers=owner, json={"failSafeState": False}
        )
        accepted = await env.client.post(
            f"/api/triggers/{trigger_id}/actions",
            headers=owner,
            json={
                "type": "RELAY",
                "config": {"deviceId": undecided["id"], "durationSeconds": 5},
                "includeThumbnail": False,
            },
        )
        assert accepted.status_code == 201, accepted.text
        assert accepted.json()["tier"] == "PHYSICAL"

    async def test_action_cannot_target_another_orgs_device(
        self, env: Env, seeded: dict, auth
    ) -> None:
        owner = await auth(seeded["owner_email"])
        intruder = await auth(seeded["intruder_email"])
        foreign = await _create(env, intruder, name="theirs")
        trigger_id = await _trigger(env, owner, seeded)
        response = await env.client.post(
            f"/api/triggers/{trigger_id}/actions",
            headers=owner,
            json={"type": "RELAY", "config": {"deviceId": foreign["id"], "durationSeconds": 5}},
        )
        assert response.status_code == 400
        assert response.json()["detail"] == "Device not found"

    async def _event_with_relay_action(
        self,
        session_factory,
        seeded: dict,
        device_id: str,  # noqa: ANN001
    ) -> str:
        async with session_factory() as session:
            trigger = Trigger(
                org_id=seeded["org_id"],
                source_id=seeded["source_id"],
                name="t",
                preset_id="person_in_zone",
                config={},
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
            event = Event(
                org_id=seeded["org_id"],
                source_id=seeded["source_id"],
                trigger_id=trigger.id,
                status=EventStatus.CONFIRMED,
                stage=PipelineStage.STAGE_2_SPECIALIST,
                confidence=0.9,
                summary="person at gate",
                captured_at=datetime.now(UTC),
                dedup_key="k1",
            )
            session.add(event)
            await session.commit()
            return event.id

    async def test_trigger_creates_a_delivery_that_is_delivered_only_after_ack(
        self, env: Env, seeded: dict, auth, session_factory, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("NOTIFICATIONS_DRY_RUN", "false")
        owner = await auth(seeded["owner_email"])
        sim = await _online_device(env, owner, seeded, **NO_CONFIRM)
        event_id = await self._event_with_relay_action(session_factory, seeded, sim.device_id)
        orchestrator = ActionOrchestrator()

        async with session_factory() as session:
            assert await orchestrator.plan_deliveries(session, event_id) == 1
            await session.commit()
        async with session_factory() as session:
            await orchestrator.execute_pending(session, event_id)
            await session.commit()

        async with session_factory() as session:
            delivery = (await session.execute(sa.select(ActionDelivery))).scalar_one()
            command = (await session.execute(sa.select(DeviceCommand))).scalar_one()
        assert delivery.status is DeliveryStatus.DELIVERED
        assert command.status is CommandStatus.ACKED and command.event_id == event_id
        [published] = env.commands
        envelope = protocol.parse_command(published.payload)
        assert envelope is not None
        assert protocol.verify_command(sim.key, envelope, expected_device_id=sim.device_id) is None
        assert envelope.params == {"state": True, "duration_s": 15}

    async def test_silent_device_leaves_the_delivery_pending_for_retry(
        self, env: Env, seeded: dict, auth, session_factory, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("NOTIFICATIONS_DRY_RUN", "false")
        owner = await auth(seeded["owner_email"])
        sim = await _online_device(env, owner, seeded, **NO_CONFIRM)
        sim.behaviour = "silent"
        event_id = await self._event_with_relay_action(session_factory, seeded, sim.device_id)
        orchestrator = ActionOrchestrator()
        async with session_factory() as session:
            await orchestrator.plan_deliveries(session, event_id)
            await session.commit()
        async with session_factory() as session:
            await orchestrator.execute_pending(session, event_id)
            await session.commit()
        async with session_factory() as session:
            delivery = (await session.execute(sa.select(ActionDelivery))).scalar_one()
        assert delivery.status is DeliveryStatus.PENDING
        assert delivery.next_attempt_at is not None
        assert "ack" in (delivery.error or "")

    async def test_device_requiring_confirmation_waits_for_a_human(
        self, env: Env, seeded: dict, auth, session_factory, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("NOTIFICATIONS_DRY_RUN", "false")
        owner = await auth(seeded["owner_email"])
        sim = await _online_device(env, owner, seeded, requiresConfirmation=True)
        event_id = await self._event_with_relay_action(session_factory, seeded, sim.device_id)
        orchestrator = ActionOrchestrator()
        async with session_factory() as session:
            await orchestrator.plan_deliveries(session, event_id)
            await session.commit()
        async with session_factory() as session:
            await orchestrator.execute_pending(session, event_id)
            await session.commit()
            delivery = (await session.execute(sa.select(ActionDelivery))).scalar_one()
        assert delivery.status is DeliveryStatus.AWAITING_CONFIRMATION
        assert env.commands == []

        async with session_factory() as session:
            user_id = (
                await session.execute(
                    sa.text("SELECT id FROM users WHERE email = :e"), {"e": seeded["owner_email"]}
                )
            ).scalar_one()
            assert await orchestrator.confirm_delivery(
                session, delivery.id, user_id=user_id, org_id=seeded["org_id"]
            )
            await session.commit()
        async with session_factory() as session:
            delivery = (await session.execute(sa.select(ActionDelivery))).scalar_one()
        assert delivery.status is DeliveryStatus.DELIVERED
        assert len(env.commands) == 1


# ------------------------------------------------------------------ third party


PUBLIC = "https://8.8.8.8"


class TestThirdPartyDevices:
    async def _register(self, env: Env, owner: dict, **overrides):  # noqa: ANN003, ANN202
        body = {
            "name": "Plug",
            "kind": "HOME_ASSISTANT",
            "address": PUBLIC,
            "config": {"entity_id": "switch.siren"},
            "secret": "long-lived-token",
            "failSafeState": False,
            "confirmTarget": True,
            **overrides,
        }
        return await env.client.post("/api/devices", headers=owner, json=body)

    async def test_registration_stores_the_secret_encrypted_and_never_returns_it(
        self, env: Env, seeded: dict, auth, session_factory
    ) -> None:
        owner = await auth(seeded["owner_email"])
        response = await self._register(env, owner)
        assert response.status_code == 201, response.text
        assert "long-lived-token" not in response.text
        assert response.json()["trustTier"] == "third_party"
        assert "lower trust" in response.json()["notice"]
        async with session_factory() as session:
            row = (await session.execute(sa.select(Device))).scalar_one()
        assert row.secret_encrypted and "long-lived-token" not in row.secret_encrypted
        assert decrypt_secret(row.secret_encrypted) == "long-lived-token"

    @pytest.mark.parametrize(
        "address",
        [
            "https://127.0.0.1",
            "https://169.254.169.254/latest",
            "https://10.0.0.5",
            "https://192.168.1.20",
            "https://[::1]",
            "http://8.8.8.8",
            "https://user:pw@8.8.8.8",
        ],
    )
    async def test_internal_and_unsafe_addresses_are_rejected(
        self, env: Env, seeded: dict, auth, address: str
    ) -> None:
        owner = await auth(seeded["owner_email"])
        response = await self._register(env, owner, address=address)
        assert response.status_code == 400, address

    async def test_target_confirmation_is_required(self, env: Env, seeded: dict, auth) -> None:
        owner = await auth(seeded["owner_email"])
        response = await self._register(env, owner, confirmTarget=False)
        assert response.status_code == 400
        assert "confirmTarget" in response.json()["detail"]

    async def test_command_goes_through_the_adapter_and_is_scheduled_to_revert(
        self, env: Env, seeded: dict, auth, session_factory
    ) -> None:
        owner = await auth(seeded["owner_email"])
        device = (await self._register(env, owner)).json()
        body = (
            await env.client.post(
                f"/api/devices/{device['id']}/test",
                headers=owner,
                json={"state": True, "durationSeconds": 120},
            )
        ).json()
        assert body["ok"], body
        request = env.http.requests[0]  # type: ignore[attr-defined]
        assert request.url == f"{PUBLIC}/api/services/switch/turn_on"
        assert request.headers["Authorization"] == "Bearer long-lived-token"
        assert env.commands == []  # nothing on MQTT

        async with session_factory() as session:
            command = (await session.execute(sa.select(DeviceCommand))).scalar_one()
            assert command.revert_at is not None
            await session.execute(
                sa.update(DeviceCommand).values(revert_at=datetime.now(UTC) - timedelta(seconds=1))
            )
            await session.commit()

        assert await env.service.revert_third_party() == 1
        assert env.http.requests[-1].url.endswith("/turn_off")  # type: ignore[attr-defined]
        async with session_factory() as session:
            commands = (await session.execute(sa.select(DeviceCommand))).scalars().all()
        assert all(c.revert_at is None for c in commands)

    async def _due_third_party_command(self, env: Env, owner: dict, session_factory) -> None:  # noqa: ANN001
        device = (await self._register(env, owner)).json()
        await env.client.post(
            f"/api/devices/{device['id']}/test",
            headers=owner,
            json={"state": True, "durationSeconds": 120},
        )
        async with session_factory() as session:
            await session.execute(
                sa.update(DeviceCommand).values(revert_at=datetime.now(UTC) - timedelta(seconds=1))
            )
            await session.commit()

    async def test_failed_auto_off_is_retried_until_it_succeeds(
        self, env: Env, seeded: dict, auth, session_factory
    ) -> None:
        owner = await auth(seeded["owner_email"])
        await self._due_third_party_command(env, owner, session_factory)
        env.http.response = HttpResponse(500, b"{}")  # type: ignore[attr-defined]
        assert await env.service.revert_third_party() == 0
        async with session_factory() as session:
            on_cmd = (
                await session.execute(
                    sa.select(DeviceCommand).where(DeviceCommand.desired_state.is_(True))
                )
            ).scalar_one()
            # Still scheduled, pushed into the future as a lease.
            assert on_cmd.revert_at is not None
            await session.execute(
                sa.update(DeviceCommand).values(
                    revert_at=sa.case(
                        (
                            DeviceCommand.desired_state.is_(True),
                            datetime.now(UTC) - timedelta(seconds=1),
                        ),
                        else_=None,
                    )
                )
            )
            await session.commit()
        env.http.response = HttpResponse(200, b"{}")  # type: ignore[attr-defined]
        assert await env.service.revert_third_party() == 1
        async with session_factory() as session:
            rows = (await session.execute(sa.select(DeviceCommand))).scalars().all()
        assert all(c.revert_at is None for c in rows)

    async def test_auto_off_gives_up_after_bounded_retries_and_alerts(
        self, env: Env, seeded: dict, auth, session_factory
    ) -> None:
        from app.models import AuditLog
        from app.services.devices import MAX_REVERT_ATTEMPTS

        owner = await auth(seeded["owner_email"])
        await self._due_third_party_command(env, owner, session_factory)
        env.http.response = HttpResponse(500, b"{}")  # type: ignore[attr-defined]
        for _ in range(MAX_REVERT_ATTEMPTS + 1):
            await env.service.revert_third_party()
            async with session_factory() as session:
                await session.execute(
                    sa.update(DeviceCommand)
                    .where(
                        DeviceCommand.desired_state.is_(True), DeviceCommand.revert_at.is_not(None)
                    )
                    .values(revert_at=datetime.now(UTC) - timedelta(seconds=1))
                )
                await session.commit()
        async with session_factory() as session:
            on_cmd = (
                await session.execute(
                    sa.select(DeviceCommand).where(DeviceCommand.desired_state.is_(True))
                )
            ).scalar_one()
            alerts = (
                (
                    await session.execute(
                        sa.select(AuditLog).where(AuditLog.action == "device.auto_off_failed")
                    )
                )
                .scalars()
                .all()
            )
        assert on_cmd.revert_at is None
        assert len(alerts) == 1

    async def test_guard_refusal_at_send_time_is_permanent(
        self, env: Env, seeded: dict, auth
    ) -> None:
        owner = await auth(seeded["owner_email"])
        device = (await self._register(env, owner)).json()
        env.http.blocked = True  # type: ignore[attr-defined]
        outcome = await env.service.dispatch(
            org_id=seeded["org_id"],
            device_id=device["id"],
            state=True,
            duration_s=10,
            command_id="cmd_blocked_1",
            event_id=None,
        )
        assert not outcome.ok and not outcome.retryable

    async def test_http_5xx_is_retryable(self, env: Env, seeded: dict, auth) -> None:
        owner = await auth(seeded["owner_email"])
        device = (await self._register(env, owner)).json()
        env.http.response = HttpResponse(503)  # type: ignore[attr-defined]
        outcome = await env.service.dispatch(
            org_id=seeded["org_id"],
            device_id=device["id"],
            state=True,
            duration_s=10,
            command_id="cmd_5xx_1",
            event_id=None,
        )
        assert not outcome.ok and outcome.retryable

    async def test_webhook_query_string_is_hidden_in_responses(
        self, env: Env, seeded: dict, auth
    ) -> None:
        owner = await auth(seeded["owner_email"])
        response = await self._register(
            env,
            owner,
            kind="WEBHOOK",
            address=f"{PUBLIC}/hook?token=abc123&s={{{{state}}}}",
            config={},
            secret=None,
        )
        assert response.status_code == 201, response.text
        assert "abc123" not in response.text


# ------------------------------------------------------------------ safe fetch


class TestSafeFetch:
    async def test_connects_to_the_vetted_ip_with_the_original_host(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, content=b"ok")

        async def resolver(_host: str, _port: int) -> list[str]:
            return ["8.8.4.4"]

        response = await safe_request(
            HttpRequest("GET", "https://device.example.com/a?b=1", {"Host": "evil.internal"}),
            resolver=resolver,
            transport=httpx.MockTransport(handler),
        )
        assert response.status == 200 and response.body == b"ok"
        assert seen[0].url.host == "8.8.4.4"
        assert seen[0].headers["host"] == "device.example.com"
        assert seen[0].url.query == b"b=1"

    async def test_refuses_names_that_resolve_internally(self) -> None:
        async def resolver(_host: str, _port: int) -> list[str]:
            return ["8.8.8.8", "10.0.0.1"]

        with pytest.raises(UnsafeTarget):
            await safe_request(
                HttpRequest("GET", "https://rebind.example.com/"),
                resolver=resolver,
                transport=httpx.MockTransport(lambda _r: httpx.Response(200)),
            )

    async def test_redirects_are_not_followed(self) -> None:
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(302, headers={"location": "http://169.254.169.254/"})

        response = await safe_request(
            HttpRequest("GET", "https://8.8.8.8/"), transport=httpx.MockTransport(handler)
        )
        assert response.status == 302

    async def test_response_size_is_capped(self) -> None:
        with pytest.raises(ResponseTooLarge):
            await safe_request(
                HttpRequest("GET", "https://8.8.8.8/"),
                max_bytes=10,
                transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=b"x" * 100)),
            )


# ------------------------------------------------------------------ broker files


class TestBrokerFiles:
    def test_password_hash_format(self) -> None:
        hashed = mosquitto_password_hash("pw", salt=bytes(12))
        scheme, iterations, salt, digest = hashed.strip("$").split("$")
        assert (scheme, iterations) == ("7", "101")
        assert salt == "AAAAAAAAAAAAAAAA" and len(digest) == 88

    async def test_acl_and_passwd_are_least_privilege_and_skip_revoked(
        self, env: Env, seeded: dict, auth, session_factory
    ) -> None:
        owner = await auth(seeded["owner_email"])
        live = await _online_device(env, owner, seeded, name="live")
        dead = await _online_device(env, owner, seeded, name="dead")
        await env.client.post(f"/api/devices/{dead.device_id}/revoke", headers=owner)
        async with session_factory() as session:
            rows = [
                d
                for d in (await session.execute(sa.select(Device))).scalars().all()
                if d.status is not DeviceStatus.REVOKED and d.mqtt_password_hash
            ]
        passwd = render_passwd("vp_platform", "platform-pw", rows)
        acl = render_acl("vp_platform", rows)
        assert f"{live.device_id}:$7$" in passwd and dead.device_id not in passwd
        assert dead.device_id not in acl
        assert f"topic read vp/{seeded['org_id']}/{live.device_id}/cmd" in acl
        assert "topic write vp/+/+/cmd" in acl  # platform only
        device_block = acl.split(f"user {live.device_id}")[1].split("user ")[0]
        assert "+" not in device_block and "#" not in device_block
        assert "platform-pw" not in passwd


class TestGapClosure:
    async def test_confirmation_is_the_default_and_opt_out_is_explicit_and_audited(
        self, env: Env, seeded: dict, auth, session_factory
    ) -> None:
        owner = await auth(seeded["owner_email"])
        device = await _create(env, owner)
        assert device["requiresConfirmation"] is True
        refused = await env.client.post(
            "/api/devices",
            headers=owner,
            json={"name": "x", "failSafeState": False, "requiresConfirmation": False},
        )
        assert refused.status_code == 400
        assert "acknowledgeConfirmationOptOut" in refused.json()["detail"]
        refused_patch = await env.client.patch(
            f"/api/devices/{device['id']}", headers=owner, json={"requiresConfirmation": False}
        )
        assert refused_patch.status_code == 400
        ok = await env.client.patch(
            f"/api/devices/{device['id']}",
            headers=owner,
            json={"requiresConfirmation": False, "acknowledgeConfirmationOptOut": True},
        )
        assert ok.status_code == 200 and ok.json()["requiresConfirmation"] is False
        async with session_factory() as session:
            actions = (
                (
                    await session.execute(
                        sa.select(AuditLog.action).where(
                            AuditLog.action == "device.confirmation_opted_out"
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert len(actions) == 1

    async def test_replayed_state_report_is_dropped(
        self, env: Env, seeded: dict, auth, session_factory
    ) -> None:
        owner = await auth(seeded["owner_email"])
        sim = await _online_device(env, owner, seeded)
        first = sim.last_report
        assert first is not None
        # A report with relay_on flipped but an older timestamp, signed by a captured key
        # window, must not move state. Replay the original after a newer one.
        sim.relay_on = True
        await sim.heartbeat()
        async with session_factory() as session:
            before = (await session.execute(sa.select(Device.last_state_on))).scalar_one()
        assert before is True
        await env.transport.inject(sim.topic(topics.HEARTBEAT), first.model_dump_json().encode())
        newest = sim.last_report
        assert newest is not None
        await env.transport.inject(sim.topic(topics.HEARTBEAT), newest.model_dump_json().encode())
        async with session_factory() as session:
            row = (await session.execute(sa.select(Device))).scalar_one()
        assert row.last_state_on is True
        assert row.last_report_ts == newest.ts

    async def test_replay_of_the_same_report_does_not_re_log_state(
        self, env: Env, seeded: dict, auth, session_factory
    ) -> None:
        owner = await auth(seeded["owner_email"])
        sim = await _online_device(env, owner, seeded)
        sim.relay_on = True
        await sim.heartbeat()
        report = sim.last_report
        assert report is not None
        async with session_factory() as session:
            logs = len((await session.execute(sa.select(DeviceStateLog))).scalars().all())
        # The device turns off, then an attacker replays the captured "on" report.
        sim.relay_on = False
        await sim.heartbeat()
        await env.transport.inject(sim.topic(topics.HEARTBEAT), report.model_dump_json().encode())
        async with session_factory() as session:
            row = (await session.execute(sa.select(Device))).scalar_one()
            after = len((await session.execute(sa.select(DeviceStateLog))).scalars().all())
        assert row.last_state_on is False
        assert after == logs + 1

    def test_auto_off_query_locks_rows_and_skips_locked_ones(self) -> None:
        from sqlalchemy.dialects import postgresql

        from app.services.devices import due_revert_query

        sql = str(due_revert_query(datetime.now(UTC)).compile(dialect=postgresql.dialect()))
        assert "FOR UPDATE SKIP LOCKED" in sql

    async def test_third_party_http_runs_without_an_open_db_session(
        self, env: Env, seeded: dict, auth, monkeypatch
    ) -> None:
        import app.services.devices as devices_module

        open_sessions = 0
        real_scope = devices_module.session_scope
        seen: list[int] = []

        class Tracked:
            def __init__(self) -> None:
                self.inner = real_scope()

            async def __aenter__(self):  # noqa: ANN204
                nonlocal open_sessions
                open_sessions += 1
                return await self.inner.__aenter__()

            async def __aexit__(self, *exc):  # noqa: ANN002, ANN204
                nonlocal open_sessions
                open_sessions -= 1
                return await self.inner.__aexit__(*exc)

        monkeypatch.setattr(devices_module, "session_scope", Tracked)

        async def sender(request: HttpRequest) -> HttpResponse:
            seen.append(open_sessions)
            return HttpResponse(200, b"{}")

        env.service.http_sender = sender
        owner = await auth(seeded["owner_email"])
        device = (await TestThirdPartyDevices()._register(env, owner)).json()
        body = (
            await env.client.post(
                f"/api/devices/{device['id']}/test",
                headers=owner,
                json={"state": True, "durationSeconds": 60},
            )
        ).json()
        assert body["ok"], body
        assert seen == [0]


class TestBrokerSync:
    async def _setup(self, env: Env, seeded: dict, auth, tmp_path, monkeypatch):  # noqa: ANN001, ANN202
        from app.config import get_settings
        from app.services.mosquitto_export import BrokerSync

        monkeypatch.setattr(get_settings(), "MQTT_PASSWORD", "platform-pw")
        sync = BrokerSync(tmp_path, [])
        env.client._app.state.broker_sync = sync  # type: ignore[attr-defined]
        return await auth(seeded["owner_email"]), sync

    async def test_claim_rotate_and_revoke_reach_the_broker_files(
        self, env: Env, seeded: dict, auth, tmp_path, monkeypatch, session_factory
    ) -> None:

        owner, sync = await self._setup(env, seeded, auth, tmp_path, monkeypatch)
        await sync.sync()
        assert sync._dirty is False

        sim = await _online_device(env, owner, seeded)
        assert sync._dirty is True  # claim marked the registry as changed
        result = await sync.sync()
        assert result.changed and result.verified
        assert f"{sim.device_id}:$7$" in (tmp_path / "passwd").read_text()
        assert f"user {sim.device_id}" in (tmp_path / "acl").read_text()
        assert oct((tmp_path / "passwd").stat().st_mode & 0o777) == "0o600"

        old = (tmp_path / "passwd").read_text()
        await env.client.post(f"/api/devices/{sim.device_id}/rotate-credentials", headers=owner)
        assert sync._dirty is True
        await sync.sync()
        assert (tmp_path / "passwd").read_text() != old

        await env.client.post(f"/api/devices/{sim.device_id}/revoke", headers=owner)
        assert sync._dirty is True
        await sync.sync()
        assert sim.device_id not in (tmp_path / "passwd").read_text()
        assert sim.device_id not in (tmp_path / "acl").read_text()

    async def test_unchanged_registry_does_not_rewrite_or_reload(
        self, env: Env, seeded: dict, auth, tmp_path, monkeypatch
    ) -> None:
        _owner, sync = await self._setup(env, seeded, auth, tmp_path, monkeypatch)
        await sync.sync()
        again = await sync.sync()
        assert again.changed is False and again.verified is True
        assert await sync.run_if_due() is None

    async def test_failed_reload_keeps_the_sync_dirty_for_a_retry(
        self, env: Env, seeded: dict, auth, tmp_path, monkeypatch
    ) -> None:
        owner, sync = await self._setup(env, seeded, auth, tmp_path, monkeypatch)
        sync.reload_command = ["false"]
        await _online_device(env, owner, seeded)
        result = await sync.sync()
        assert result.changed and result.verified and not result.reloaded
        assert sync._dirty is True


# ------------------------------------------------------------------ certificates, HA, live disconnect


def _make_ca(directory):  # noqa: ANN001, ANN202
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test Device CA")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_file = directory / "device-ca.crt"
    key_file = directory / "device-ca.key"
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert, str(cert_file), str(key_file)


class TestClientCertificatesAndLiveDisconnect:
    async def _setup(self, env: Env, seeded: dict, auth, tmp_path, monkeypatch, session_factory):  # noqa: ANN001, ANN202
        from app.config import get_settings
        from app.services.broker_control import FakeBrokerControl
        from app.services.device_certs import FileCaIssuer
        from app.services.leases import InMemoryLease
        from app.services.mosquitto_export import BrokerSync

        monkeypatch.setattr(get_settings(), "MQTT_PASSWORD", "platform-pw")
        ca, cert_file, key_file = _make_ca(tmp_path)
        issuer = FileCaIssuer(cert_file, key_file)
        out = tmp_path / "broker"
        control = FakeBrokerControl()
        sync = BrokerSync(out, [], lease=InMemoryLease(), control=control, issuer=issuer)
        app = env.client._app  # type: ignore[attr-defined]
        app.state.broker_sync = sync
        app.state.cert_issuer = issuer
        async with session_factory() as session:
            await session.execute(
                sa.text(
                    "UPDATE feature_flags SET enabled = 1 WHERE key IN "
                    "('feature.device_client_certs', 'feature.broker_live_disconnect')"
                )
            )
            await session.commit()
        app.state.flags.invalidate()
        return await auth(seeded["owner_email"]), sync, control, ca, out

    async def test_issue_stores_fingerprint_only_and_writes_acl(
        self, env: Env, seeded: dict, auth, tmp_path, monkeypatch, session_factory
    ) -> None:
        from cryptography import x509
        from cryptography.hazmat.primitives import serialization

        owner, sync, _control, ca, out = await self._setup(
            env, seeded, auth, tmp_path, monkeypatch, session_factory
        )
        device = await _create(env, owner)
        response = await env.client.post(
            f"/api/devices/{device['id']}/issue-certificate", headers=owner
        )
        assert response.status_code == 200, response.text
        body = response.json()
        cert = x509.load_pem_x509_certificate(body["certificate"].encode())
        assert cert.subject.rfc4514_string() == f"CN={device['id']}"
        cert.verify_directly_issued_by(ca)  # raises when the CA did not issue it
        assert "PRIVATE KEY" in body["privateKey"]
        assert body["signingKey"]

        async with session_factory() as session:
            row = (
                await session.execute(sa.select(Device).where(Device.id == device["id"]))
            ).scalar_one()
            assert row.mqtt_cert_fingerprint == body["fingerprint"]
            assert (
                row.mqtt_cert_fingerprint
                == __import__("hashlib")
                .sha256(cert.public_bytes(serialization.Encoding.DER))
                .hexdigest()
            )
            stored = " ".join(str(getattr(row, c.name)) for c in Device.__table__.columns)
            assert "PRIVATE KEY" not in stored
            audit_rows = (
                (
                    await session.execute(
                        sa.select(AuditLog).where(AuditLog.action == "device.certificate_issued")
                    )
                )
                .scalars()
                .all()
            )
            assert audit_rows and body["fingerprint"] in str(audit_rows[0].metadata_json)

        result = await sync.sync()
        assert result is not None and result.changed and result.verified
        assert f"user {device['id']}" in (out / "acl").read_text()
        assert device["id"] not in (out / "passwd").read_text()  # no password for cert devices

    async def test_issue_is_off_or_unconfigured_by_default(
        self, env: Env, seeded: dict, auth, tmp_path, monkeypatch, session_factory
    ) -> None:
        owner, _sync, _control, _ca, _out = await self._setup(
            env, seeded, auth, tmp_path, monkeypatch, session_factory
        )
        device = await _create(env, owner)
        app = env.client._app  # type: ignore[attr-defined]
        app.state.cert_issuer = None
        missing = await env.client.post(
            f"/api/devices/{device['id']}/issue-certificate", headers=owner
        )
        assert missing.status_code == 503
        async with session_factory() as session:
            await session.execute(
                sa.text(
                    "UPDATE feature_flags SET enabled = 0 WHERE key = 'feature.device_client_certs'"
                )
            )
            await session.commit()
        app.state.flags.invalidate()
        off = await env.client.post(f"/api/devices/{device['id']}/issue-certificate", headers=owner)
        assert off.status_code == 404

    async def test_revoke_puts_the_serial_on_the_crl_and_disconnects(
        self, env: Env, seeded: dict, auth, tmp_path, monkeypatch, session_factory
    ) -> None:
        from cryptography import x509

        owner, sync, control, ca, out = await self._setup(
            env, seeded, auth, tmp_path, monkeypatch, session_factory
        )
        device = await _create(env, owner)
        first = (
            await env.client.post(f"/api/devices/{device['id']}/issue-certificate", headers=owner)
        ).json()
        await sync.sync()
        # Reissue: the first certificate is replaced and must be revoked.
        second = (
            await env.client.post(f"/api/devices/{device['id']}/issue-certificate", headers=owner)
        ).json()
        assert second["serial"] != first["serial"]
        result = await sync.sync()
        assert result is not None and result.disconnected == 1
        assert control.disconnected == [device["id"]] * 2  # issue, then reissue
        crl = x509.load_pem_x509_crl((out / "crl.pem").read_bytes())
        assert crl.is_signature_valid(ca.public_key())
        assert {format(e.serial_number, "x") for e in crl} == {first["serial"]}

        await env.client.post(f"/api/devices/{device['id']}/revoke", headers=owner)
        result = await sync.sync()
        assert result is not None and result.disconnected == 1
        assert control.disconnected == [device["id"]] * 3
        crl = x509.load_pem_x509_crl((out / "crl.pem").read_bytes())
        assert {format(e.serial_number, "x") for e in crl} == {first["serial"], second["serial"]}
        assert device["id"] not in (out / "acl").read_text()
        async with session_factory() as session:
            row = (
                await session.execute(sa.select(Device).where(Device.id == device["id"]))
            ).scalar_one()
            assert row.mqtt_disconnect_pending is False
            assert row.mqtt_cert_fingerprint is None
        # Nothing pending now: a further pass does not call the broker again.
        again = await sync.sync()
        assert again is not None and again.disconnected == 0
        assert len(control.disconnected) == 3

    async def test_expired_revoked_serials_are_pruned_from_row_and_crl(
        self, env: Env, seeded: dict, auth, tmp_path, monkeypatch, session_factory
    ) -> None:
        from app.services.device_certs import revoked_entry
        from app.services.mosquitto_export import _prune_revoked_serials

        owner, sync, _control, _ca, _out = await self._setup(
            env, seeded, auth, tmp_path, monkeypatch, session_factory
        )
        device = await _create(env, owner)
        now = datetime.now(UTC)
        live = revoked_entry("0a01", now + timedelta(days=30))
        gone = revoked_entry("0a02", now - timedelta(days=3))
        legacy = "0a03"
        async with session_factory() as session:
            await session.execute(
                sa.update(Device)
                .where(Device.id == device["id"])
                .values(mqtt_revoked_cert_serials=[live, gone, legacy])
            )
            await session.commit()
        assert await _prune_revoked_serials(now) == 1
        async with session_factory() as session:
            row = (
                await session.execute(sa.select(Device).where(Device.id == device["id"]))
            ).scalar_one()
            assert row.mqtt_revoked_cert_serials == [live, legacy]

    async def test_prune_skips_clean_devices_and_export_load_is_read_only(
        self, env: Env, seeded: dict, auth, tmp_path, monkeypatch, session_factory
    ) -> None:
        from app.services.device_certs import revoked_entry
        from app.services.mosquitto_export import _load_revoked_serials, _prune_revoked_serials

        owner, sync, _control, _ca, _out = await self._setup(
            env, seeded, auth, tmp_path, monkeypatch, session_factory
        )
        device = await _create(env, owner)
        now = datetime.now(UTC)
        gone = revoked_entry("0b02", now - timedelta(days=3))
        async with session_factory() as session:
            await session.execute(
                sa.update(Device)
                .where(Device.id == device["id"])
                .values(mqtt_revoked_cert_serials=[gone])
            )
            await session.commit()
        # The loader (also used by the manual export) reports and never writes.
        assert await _load_revoked_serials() == ["0b02"]
        async with session_factory() as session:
            row = (
                await session.execute(sa.select(Device).where(Device.id == device["id"]))
            ).scalar_one()
            assert row.mqtt_revoked_cert_serials == [gone]
        # The sync prunes it.
        await sync.sync()
        async with session_factory() as session:
            row = (
                await session.execute(sa.select(Device).where(Device.id == device["id"]))
            ).scalar_one()
            assert row.mqtt_revoked_cert_serials == []
        assert await _prune_revoked_serials(now) == 0

    async def test_disconnect_version_increments_in_sql(
        self, env: Env, seeded: dict, auth, session_factory
    ) -> None:
        from app.services.devices import _request_disconnect

        owner = await auth(seeded["owner_email"])
        device = await _create(env, owner)
        async with session_factory() as a, session_factory() as b:
            da = (await a.execute(sa.select(Device).where(Device.id == device["id"]))).scalar_one()
            db = (await b.execute(sa.select(Device).where(Device.id == device["id"]))).scalar_one()
            _request_disconnect(da)
            await a.commit()
            _request_disconnect(db)
            await b.commit()
        async with session_factory() as session:
            row = (
                await session.execute(sa.select(Device).where(Device.id == device["id"]))
            ).scalar_one()
            assert row.mqtt_disconnect_version == 2

    async def test_reissue_records_the_certificate_expiry_with_the_revoked_serial(
        self, env: Env, seeded: dict, auth, tmp_path, monkeypatch, session_factory
    ) -> None:
        from app.services.device_certs import parse_revoked_entry

        owner, _sync, _control, _ca, _out = await self._setup(
            env, seeded, auth, tmp_path, monkeypatch, session_factory
        )
        device = await _create(env, owner)
        first = (
            await env.client.post(f"/api/devices/{device['id']}/issue-certificate", headers=owner)
        ).json()
        await env.client.post(f"/api/devices/{device['id']}/issue-certificate", headers=owner)
        async with session_factory() as session:
            row = (
                await session.execute(sa.select(Device).where(Device.id == device["id"]))
            ).scalar_one()
        serial, expires = parse_revoked_entry(row.mqtt_revoked_cert_serials[0])
        assert serial == first["serial"] and expires is not None and expires > datetime.now(UTC)

    async def test_newer_rotation_during_a_disconnect_is_not_cleared(
        self, env: Env, seeded: dict, auth, tmp_path, monkeypatch, session_factory
    ) -> None:
        from app.services import mosquitto_export

        owner, sync, control, _ca, _out = await self._setup(
            env, seeded, auth, tmp_path, monkeypatch, session_factory
        )
        device = await _create(env, owner)
        await env.client.post(f"/api/devices/{device['id']}/issue-certificate", headers=owner)
        original = control.disconnect

        async def disconnect_then_rotate(device_id: str) -> bool:
            ok = await original(device_id)
            # A rotation lands after the pending list was read and before the flag is cleared.
            await env.client.post(f"/api/devices/{device['id']}/issue-certificate", headers=owner)
            return ok

        monkeypatch.setattr(control, "disconnect", disconnect_then_rotate)
        first = await sync.sync()
        assert first is not None and first.disconnected == 1
        pending = await mosquitto_export._load_pending_disconnects()
        assert [item[0] for item in pending] == [device["id"]]
        monkeypatch.setattr(control, "disconnect", original)
        again = await sync.sync()
        assert again is not None and again.disconnected == 1
        assert await mosquitto_export._load_pending_disconnects() == []

    async def test_failed_disconnect_stays_pending_and_is_retried(
        self, env: Env, seeded: dict, auth, tmp_path, monkeypatch, session_factory
    ) -> None:
        owner, sync, control, _ca, _out = await self._setup(
            env, seeded, auth, tmp_path, monkeypatch, session_factory
        )
        sim = await _online_device(env, owner, seeded)
        await sync.sync()
        control.succeed = False
        await env.client.post(f"/api/devices/{sim.device_id}/revoke", headers=owner)
        result = await sync.sync()
        assert result is not None and result.disconnected == 0
        assert sync._dirty is True  # retried by the next sweep
        control.succeed = True
        result = await sync.sync()
        assert result is not None and result.disconnected == 1

    async def test_disconnect_waits_for_a_confirmed_reload(
        self, env: Env, seeded: dict, auth, tmp_path, monkeypatch, session_factory
    ) -> None:
        owner, sync, control, _ca, _out = await self._setup(
            env, seeded, auth, tmp_path, monkeypatch, session_factory
        )
        sim = await _online_device(env, owner, seeded)
        await sync.sync()
        sync.reload_command = ["false"]
        await env.client.post(f"/api/devices/{sim.device_id}/revoke", headers=owner)
        result = await sync.sync()
        assert result is not None and not result.reloaded
        assert control.disconnected == []  # it would just reconnect on the old files

    async def test_disconnect_is_gated_by_its_flag(
        self, env: Env, seeded: dict, auth, tmp_path, monkeypatch, session_factory
    ) -> None:
        owner, sync, control, _ca, _out = await self._setup(
            env, seeded, auth, tmp_path, monkeypatch, session_factory
        )

        async def off(key: str) -> bool:
            return key != "feature.broker_live_disconnect"

        sync.flag = off
        sim = await _online_device(env, owner, seeded)
        await env.client.post(f"/api/devices/{sim.device_id}/revoke", headers=owner)
        await sync.sync()
        assert control.disconnected == []

    async def test_two_replicas_syncing_at_once_run_one_sync(
        self, env: Env, seeded: dict, auth, tmp_path, monkeypatch, session_factory
    ) -> None:
        from app.services import mosquitto_export
        from app.services.leases import InMemoryLease
        from app.services.mosquitto_export import BrokerSync

        owner, _sync, _control, _ca, _out = await self._setup(
            env, seeded, auth, tmp_path, monkeypatch, session_factory
        )
        await _online_device(env, owner, seeded)
        shared = tmp_path / "shared"
        lease = InMemoryLease()
        a = BrokerSync(shared, [], lease=lease)
        b = BrokerSync(shared, [], lease=lease)

        loads = 0
        gate = asyncio.Event()
        real = mosquitto_export._load_rows

        async def slow_load():  # noqa: ANN202
            nonlocal loads
            loads += 1
            await gate.wait()
            return await real()

        monkeypatch.setattr(mosquitto_export, "_load_rows", slow_load)
        first = asyncio.create_task(a.sync())
        await asyncio.sleep(0.05)
        second = await b.sync()  # a holds the lease while it is loading
        assert second is None
        gate.set()
        result = await first
        assert result is not None and result.verified
        assert loads == 1
        passwd, acl = (shared / "passwd").read_text(), (shared / "acl").read_text()

        # Once the lease is free the other replica syncs and produces identical, unchanged files.
        third = await b.sync()
        assert third is not None and third.changed is False and third.verified
        assert (shared / "passwd").read_text() == passwd
        assert (shared / "acl").read_text() == acl

    async def test_change_announced_on_one_replica_wakes_the_lease_holder(
        self, env: Env, seeded: dict, auth, tmp_path, monkeypatch, session_factory
    ) -> None:
        from app.services.leases import InMemoryLease
        from app.services.mosquitto_export import BrokerSync

        await self._setup(env, seeded, auth, tmp_path, monkeypatch, session_factory)
        lease = InMemoryLease()
        holder = BrokerSync(tmp_path / "s", [], 3600, lease=lease)
        other = BrokerSync(tmp_path / "s", [], 3600, lease=lease)
        assert await holder.run_if_due() is not None
        assert await holder.run_if_due() is None  # nothing changed, reconcile not due
        await other.announce()  # a claim handled by the other replica
        other._dirty = False
        assert await holder.run_if_due() is not None

    async def test_expired_lease_does_not_block_and_stale_release_is_ignored(self) -> None:
        from app.services.leases import InMemoryLease

        lease = InMemoryLease()
        old = await lease.acquire("x", 0)
        assert old is not None
        new = await lease.acquire("x", 30)  # ttl 0 expired, so the next replica takes over
        assert new is not None
        await lease.release("x", old)  # the old owner cannot free the new owner's lease
        assert await lease.acquire("x", 30) is None
        await lease.release("x", new)
        assert await lease.acquire("x", 30) is not None

    async def test_command_control_substitutes_and_validates(self) -> None:
        from app.services.broker_control import CommandBrokerControl

        assert await CommandBrokerControl(["true", "{client_id}"]).disconnect("dev_abc123")
        assert not await CommandBrokerControl(["false", "{client_id}"]).disconnect("dev_abc123")
        assert not await CommandBrokerControl(["true", "{client_id}"]).disconnect("a b; rm -rf /")
        with pytest.raises(ValueError, match="client_id"):
            CommandBrokerControl(["true"])


# ------------------------------------------------------------------ rate limits and offline push


async def _flag_on(session_factory, env: Env, *keys: str) -> None:  # noqa: ANN001
    async with session_factory() as session:
        for key in keys:
            await session.execute(
                sa.text("UPDATE feature_flags SET enabled = 1 WHERE key = :k"), {"k": key}
            )
        await session.commit()
    env.service.flags.invalidate()


class TestThirdPartyRateLimits:
    async def _device(self, env: Env, owner: dict, **config) -> dict:  # noqa: ANN003
        response = await env.client.post(
            "/api/devices",
            headers=owner,
            json={
                "name": "Plug",
                "kind": "HOME_ASSISTANT",
                "address": PUBLIC,
                "config": {"entity_id": "switch.siren", **config},
                "secret": "tok",
                "failSafeState": False,
                "confirmTarget": True,
            },
        )
        assert response.status_code == 201, response.text
        return response.json()

    async def _on(self, env: Env, seeded: dict, device_id: str, n: int):  # noqa: ANN202
        return await env.service.dispatch(
            org_id=seeded["org_id"],
            device_id=device_id,
            state=True,
            duration_s=10,
            command_id=f"cmd_rate_{n:04d}_xxxx",
            event_id=None,
        )

    async def test_unlimited_while_the_flag_is_off(
        self, env: Env, seeded: dict, auth, session_factory
    ) -> None:
        owner = await auth(seeded["owner_email"])
        device = await self._device(env, owner, maxOnPerMinute=1)
        assert (await self._on(env, seeded, device["id"], 1)).ok
        assert (await self._on(env, seeded, device["id"], 2)).ok

    async def test_per_minute_limit_rejects_and_off_still_works(
        self, env: Env, seeded: dict, auth, session_factory
    ) -> None:
        await _flag_on(session_factory, env, "feature.third_party_rate_limits")
        owner = await auth(seeded["owner_email"])
        device = await self._device(env, owner, maxOnPerMinute=2)
        assert (await self._on(env, seeded, device["id"], 1)).ok
        assert (await self._on(env, seeded, device["id"], 2)).ok
        third = await self._on(env, seeded, device["id"], 3)
        assert not third.ok and not third.retryable and "per minute" in (third.error or "")
        off = await env.service.dispatch(
            org_id=seeded["org_id"],
            device_id=device["id"],
            state=False,
            duration_s=None,
            command_id="cmd_rate_off_xxxx",
            event_id=None,
        )
        assert off.ok

    async def test_per_hour_limit_counts_older_commands(
        self, env: Env, seeded: dict, auth, session_factory
    ) -> None:
        await _flag_on(session_factory, env, "feature.third_party_rate_limits")
        owner = await auth(seeded["owner_email"])
        device = await self._device(env, owner, maxOnPerHour=2)
        assert (await self._on(env, seeded, device["id"], 1)).ok
        assert (await self._on(env, seeded, device["id"], 2)).ok
        async with session_factory() as session:
            await session.execute(
                sa.update(DeviceCommand).values(
                    created_at=datetime.now(UTC) - timedelta(minutes=30)
                )
            )
            await session.commit()
        result = await self._on(env, seeded, device["id"], 3)
        assert not result.ok and "per hour" in (result.error or "")

    async def test_repeated_command_id_is_not_counted_twice(
        self, env: Env, seeded: dict, auth, session_factory
    ) -> None:
        await _flag_on(session_factory, env, "feature.third_party_rate_limits")
        owner = await auth(seeded["owner_email"])
        device = await self._device(env, owner, maxOnPerMinute=1)
        assert (await self._on(env, seeded, device["id"], 1)).ok
        assert (await self._on(env, seeded, device["id"], 1)).ok

    async def test_rate_check_takes_a_row_lock_on_the_device(
        self, env: Env, seeded: dict, auth, session_factory, monkeypatch
    ) -> None:
        await _flag_on(session_factory, env, "feature.third_party_rate_limits")
        owner = await auth(seeded["owner_email"])
        device = await self._device(env, owner, maxOnPerMinute=5)
        locked: list[bool] = []
        original = sa.Select.with_for_update

        def spy(self, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
            locked.append(True)
            return original(self, *args, **kwargs)

        monkeypatch.setattr(sa.Select, "with_for_update", spy)
        assert (await self._on(env, seeded, device["id"], 1)).ok
        assert locked


class TestOfflineNotification:
    async def _offline(self, env: Env, seeded: dict, owner: dict) -> None:
        sim = await _online_device(env, owner, seeded)
        await env.transport.inject(sim.topic("lwt"), b"offline")

    async def test_owner_is_notified_when_the_flag_is_on(
        self, env: Env, seeded: dict, auth, session_factory
    ) -> None:
        await _flag_on(session_factory, env, "feature.device_offline_notifications")
        sent: list[tuple[str, dict]] = []

        async def notifier(org_id: str, message: dict) -> None:
            sent.append((org_id, message))

        env.service.notifier = notifier
        owner = await auth(seeded["owner_email"])
        await self._offline(env, seeded, owner)
        assert len(sent) == 1
        assert sent[0][0] == seeded["org_id"]
        assert sent[0][1]["title"] == "Device offline" and "Siren" in sent[0][1]["body"]

    async def test_no_notification_while_the_flag_is_off(
        self, env: Env, seeded: dict, auth
    ) -> None:
        sent: list[object] = []

        async def notifier(org_id: str, message: dict) -> None:
            sent.append(message)

        env.service.notifier = notifier
        await self._offline(env, seeded, await auth(seeded["owner_email"]))
        assert sent == []

    async def test_a_failing_notifier_does_not_undo_the_offline_state(
        self, env: Env, seeded: dict, auth, session_factory
    ) -> None:
        await _flag_on(session_factory, env, "feature.device_offline_notifications")

        async def notifier(org_id: str, message: dict) -> None:
            raise RuntimeError("push down")

        env.service.notifier = notifier
        owner = await auth(seeded["owner_email"])
        await self._offline(env, seeded, owner)
        async with session_factory() as session:
            status = (await session.execute(sa.select(Device.status))).scalar_one()
        assert status is DeviceStatus.OFFLINE


class TestCommandTimeoutAlert:
    async def _timeout(self, env: Env, seeded: dict, owner: dict) -> None:
        sim = await _online_device(env, owner, seeded)
        sim.behaviour = "silent"
        outcome = await env.service.dispatch(
            org_id=seeded["org_id"],
            device_id=sim.device_id,
            state=True,
            duration_s=10,
            command_id="cmd_timeout_alert_1",
            event_id=None,
        )
        assert not outcome.ok and outcome.retryable

    async def test_timeout_is_audited_and_pushed_when_the_flag_is_on(
        self, env: Env, seeded: dict, auth, session_factory
    ) -> None:
        await _flag_on(session_factory, env, "feature.device_command_alerts")
        sent: list[dict] = []

        async def notifier(org_id: str, message: dict) -> None:
            sent.append(message)

        env.service.notifier = notifier
        await self._timeout(env, seeded, await auth(seeded["owner_email"]))
        assert len(sent) == 1 and sent[0]["title"] == "Device did not respond"
        async with session_factory() as session:
            actions = (await session.execute(sa.select(AuditLog.action))).scalars().all()
        assert "device.command_timeout" in actions

    async def test_nothing_extra_while_the_flag_is_off(
        self, env: Env, seeded: dict, auth, session_factory
    ) -> None:
        sent: list[dict] = []

        async def notifier(org_id: str, message: dict) -> None:
            sent.append(message)

        env.service.notifier = notifier
        await self._timeout(env, seeded, await auth(seeded["owner_email"]))
        assert sent == []
        async with session_factory() as session:
            actions = (await session.execute(sa.select(AuditLog.action))).scalars().all()
        assert "device.command_timeout" not in actions
