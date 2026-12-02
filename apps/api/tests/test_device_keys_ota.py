"""Ed25519 command signing, key rotation over the signed channel, and signed OTA releases.

The device is simulated with the same key ring and ``process_command`` the firmware vectors
check, so these tests exercise the cloud against the device rules, end to end with fakes.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from test_devices import Env, _create, _provision
from test_devices import env as _env_fixture
from visionpilot_core import ota
from visionpilot_core.crypto import decrypt_secret
from visionpilot_core.devices import command_keys as ck
from visionpilot_core.devices import protocol, topics

from app import config as config_module
from app.models import AuditLog, Device, FirmwareRelease
from app.services import devices as device_svc
from app.services.mqtt import Published

env = _env_fixture  # the device harness fixture, reused as is
FLAGS = ("feature.device_key_push",)
#: Enabled after the claim, so the device starts on the legacy HMAC key.
LATER = ("feature.device_ed25519",)
OTA_SEED = bytes([0x77] * 32)


async def _enable(session_factory, app, *keys: str) -> None:  # noqa: ANN001
    async with session_factory() as session:
        for key in keys:
            await session.execute(
                sa.text("UPDATE feature_flags SET enabled = 1 WHERE key = :k"), {"k": key}
            )
        await session.commit()
    app.state.flags.invalidate()


class FirmwareSim:
    """A relay with the firmware's key ring. Verifies like the device and signs reports with
    its newest HMAC key, naming the key id once it has one."""

    def __init__(
        self,
        harness: Env,
        org_id: str,
        device_id: str,
        creds: dict,
        *,
        reject_rotation: bool = False,
    ) -> None:
        self.env = harness
        self.org_id = org_id
        self.device_id = device_id
        self.ring = ck.DeviceKeyRing(hmac=[ck.HmacKey(None, bytes.fromhex(creds["signingKey"]))])
        if creds.get("commandPublicKey"):
            self.ring.add_ed25519(creds["commandKeyId"], bytes.fromhex(creds["commandPublicKey"]))
        self.nonces = protocol.NonceWindow()
        self.rejections: list[protocol.Rejection] = []
        self.accepted_actions: list[str] = []
        self.reject_rotation = reject_rotation
        self.relay_on = False
        self.reports = 0
        harness.transport.hooks.append(self._on_publish)

    def topic(self, leaf: str) -> str:
        return topics.topic(self.org_id, self.device_id, leaf)

    @property
    def signer(self) -> ck.HmacKey:
        current = self.ring.hmac[-1]
        return current

    async def _on_publish(self, message: Published) -> None:
        if message.topic != self.topic(topics.CMD):
            return
        envelope = protocol.parse_command(message.payload)
        assert envelope is not None
        rotating = envelope.action == protocol.ACTION_KEY_ROTATE
        snapshot = (list(self.ring.hmac), list(self.ring.ed25519), self.ring.require_ed25519)
        rejection = protocol.process_command(
            self.ring, envelope, expected_device_id=self.device_id, nonces=self.nonces
        )
        if rejection is None and rotating and self.reject_rotation:
            self.ring.hmac, self.ring.ed25519, self.ring.require_ed25519 = (
                snapshot[0],
                snapshot[1],
                snapshot[2],
            )
            rejection = protocol.Rejection.BAD_PARAMS
        if rejection is not None:
            self.rejections.append(rejection)
            if rotating:
                await self._ack(envelope.command_id, accepted=False, reason=rejection.value)
            return
        self.accepted_actions.append(envelope.action)
        if rotating:
            await self._ack(envelope.command_id, accepted=True, state=None)
            return
        self.relay_on = protocol.command_params(envelope).state
        await self._ack(envelope.command_id, accepted=True, state=self.relay_on)

    async def _ack(
        self,
        command_id: str,
        *,
        accepted: bool,
        state: bool | None = None,
        reason: str | None = None,
    ) -> None:
        ack = protocol.build_ack(
            self.signer.key,
            device_id=self.device_id,
            command_id=command_id,
            accepted=accepted,
            state=state,
            reason=reason,
            kid=self.signer.kid,
        )
        await self.env.transport.inject(self.topic(topics.ACK), ack.model_dump_json().encode())

    async def heartbeat(self, *, key: ck.HmacKey | None = None) -> None:
        self.reports += 1
        key = key or self.signer
        report = protocol.build_state_report(
            key.key,
            device_id=self.device_id,
            relay_on=self.relay_on,
            now=datetime.now(UTC) + timedelta(seconds=self.reports),
            kid=key.kid,
        )
        await self.env.transport.inject(
            self.topic(topics.HEARTBEAT), report.model_dump_json().encode()
        )


def _deliver_inline(transport) -> None:  # noqa: ANN001
    """Run device hooks before ``publish`` returns, so a test can assert right after the call."""

    async def publish(topic: str, payload: bytes, *, qos: int = 1, retain: bool = False) -> None:
        message = Published(topic, payload, qos, retain)
        transport.published.append(message)
        for hook in list(transport.hooks):
            await hook(message)

    transport.publish = publish


async def _setup(
    env: Env,
    seeded: dict,
    auth,
    session_factory,
    *,
    flags: tuple[str, ...] = FLAGS,
    later: tuple[str, ...] = LATER,
    **sim_kw,
):  # noqa: ANN001, ANN202
    app = env.client._app  # type: ignore[attr-defined]
    _deliver_inline(env.transport)
    await _enable(session_factory, app, *flags)
    headers = await auth(seeded["owner_email"])
    device = await _create(env, headers)
    token = (
        await env.client.post(f"/api/devices/{device['id']}/provision", headers=headers)
    ).json()["token"]
    claimed = (await env.client.post("/api/devices/claim", json={"token": token})).json()
    sim = FirmwareSim(env, seeded["org_id"], device["id"], claimed, **sim_kw)
    await sim.heartbeat()
    if later:
        await _enable(session_factory, app, *later)
    return headers, device, sim, claimed


async def _device_row(session_factory, device_id: str) -> Device:  # noqa: ANN001
    async with session_factory() as session:
        row = await session.get(Device, device_id)
        assert row is not None
        session.expunge(row)
        return row


async def _send_relay(env: Env, headers: dict, device_id: str, state: bool = True) -> dict:
    response = await env.client.post(
        f"/api/devices/{device_id}/test",
        headers=headers,
        json={"state": state, "durationSeconds": 5},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _last_command(env: Env) -> protocol.CommandEnvelope:
    envelope = protocol.parse_command(env.commands[-1].payload)
    assert envelope is not None
    return envelope


async def _audit_actions(session_factory) -> list[str]:  # noqa: ANN001
    async with session_factory() as session:
        return list((await session.execute(sa.select(AuditLog.action))).scalars().all())


# ------------------------------------------------------------------ flags and isolation


class TestFlagsAndIsolation:
    async def test_new_flags_exist_and_default_off(self, env: Env, session_factory) -> None:  # noqa: ANN001
        async with session_factory() as session:
            rows = dict(
                (
                    await session.execute(
                        sa.text(
                            "SELECT key, enabled FROM feature_flags WHERE key IN "
                            "('feature.device_ed25519', 'feature.device_key_push', 'feature.ota')"
                        )
                    )
                ).all()
            )
        assert rows == {
            "feature.device_ed25519": 0,
            "feature.device_key_push": 0,
            "feature.ota": 0,
        }

    async def test_rotate_key_is_404_while_the_flag_is_off(
        self,
        env: Env,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        headers, device, _, _ = await _setup(env, seeded, auth, session_factory, flags=())
        response = await env.client.post(
            f"/api/devices/{device['id']}/rotate-key", headers=headers, json={"kind": "hmac"}
        )
        assert response.status_code == 404

    async def test_ed25519_needs_its_own_flag(
        self,
        env: Env,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        headers, device, _, _ = await _setup(
            env, seeded, auth, session_factory, flags=("feature.device_key_push",), later=()
        )
        response = await env.client.post(
            f"/api/devices/{device['id']}/rotate-key", headers=headers, json={"kind": "ed25519"}
        )
        assert response.status_code == 404

    async def test_other_org_cannot_rotate_or_read_keys(
        self,
        env: Env,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        _, device, sim, _ = await _setup(env, seeded, auth, session_factory)
        intruder = await auth(seeded["intruder_email"])
        before = len(env.commands)
        for method, path, body in (
            ("POST", "/rotate-key", {"kind": "hmac"}),
            ("POST", "/rotate-key", {"kind": "ed25519"}),
            ("GET", "/keys", None),
        ):
            response = await env.client.request(
                method, f"/api/devices/{device['id']}{path}", headers=intruder, json=body
            )
            assert response.status_code == 404, path
        assert len(env.commands) == before
        assert sim.accepted_actions == []

    async def test_members_cannot_rotate(
        self,
        env: Env,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        _, device, _, _ = await _setup(env, seeded, auth, session_factory)
        member = await auth(seeded["member_email"])
        response = await env.client.post(
            f"/api/devices/{device['id']}/rotate-key", headers=member, json={"kind": "hmac"}
        )
        assert response.status_code == 403


# ------------------------------------------------------------------ Ed25519


class TestEd25519Commands:
    async def test_legacy_hmac_command_still_works_by_default(
        self,
        env: Env,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        headers, device, sim, _ = await _setup(env, seeded, auth, session_factory)
        await _send_relay(env, headers, device["id"])
        envelope = _last_command(env)
        assert envelope.alg is None and envelope.kid is None
        assert sim.accepted_actions == ["relay.set"]

    async def test_install_then_commands_are_ed25519(
        self,
        env: Env,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        headers, device, sim, _ = await _setup(env, seeded, auth, session_factory)
        response = await env.client.post(
            f"/api/devices/{device['id']}/rotate-key", headers=headers, json={"kind": "ed25519"}
        )
        assert response.status_code == 200, response.text
        install = _last_command(env)
        # The public key travels in a command signed with the key the device already trusts.
        assert install.action == protocol.ACTION_KEY_ROTATE and install.alg is None
        assert sim.ring.require_ed25519 and [k.kid for k in sim.ring.ed25519] == ["ed1"]
        row = await _device_row(session_factory, device["id"])
        assert row.command_alg == "ed25519" and row.command_key_id == "ed1"
        assert row.pending_command_key_id is None and row.pending_rotation_command_id is None

        await _send_relay(env, headers, device["id"])
        envelope = _last_command(env)
        assert (envelope.alg, envelope.kid) == ("ed25519", "ed1")
        assert sim.rejections == [] and sim.relay_on is True
        status_out = (
            await env.client.get(f"/api/devices/{device['id']}/keys", headers=headers)
        ).json()
        assert status_out["commandAlg"] == "ed25519" and status_out["commandKeyId"] == "ed1"
        assert "signingKey" not in status_out and "commandPublicKey" not in status_out

    async def test_downgrade_attempt_is_refused_by_the_device(
        self,
        env: Env,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        headers, device, sim, claimed = await _setup(env, seeded, auth, session_factory)
        await env.client.post(
            f"/api/devices/{device['id']}/rotate-key", headers=headers, json={"kind": "ed25519"}
        )
        # An attacker with the leaked shared HMAC key forges commands in both HMAC forms.
        leaked = bytes.fromhex(claimed["signingKey"])
        forged = [
            protocol.build_command(
                leaked,
                device_id=device["id"],
                command_id=f"cmd-forged-{i:02d}",
                state=True,
                duration_s=5,
                kid=kid,
            )
            for i, kid in enumerate((None, "k2"))
        ]
        for envelope in forged:
            await env.transport.publish(
                topics.cmd_topic(seeded["org_id"], device["id"]),
                protocol.canonical_json(envelope.model_dump(mode="json")),
            )
        assert sim.rejections == [protocol.Rejection.DOWNGRADE] * 2
        assert sim.relay_on is False

    async def test_wrong_key_id_and_bad_signature_are_refused(
        self,
        env: Env,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        headers, device, sim, _ = await _setup(env, seeded, auth, session_factory)
        await env.client.post(
            f"/api/devices/{device['id']}/rotate-key", headers=headers, json={"kind": "ed25519"}
        )
        row = await _device_row(session_factory, device["id"])
        seed = bytes.fromhex(decrypt_secret(row.command_private_encrypted or ""))
        topic = topics.cmd_topic(seeded["org_id"], device["id"])
        wrong_kid = protocol.build_command(
            b"",
            device_id=device["id"],
            command_id="cmd-wrongkid-1",
            state=True,
            duration_s=5,
            kid="ed9",
            ed25519_seed=seed,
        )
        other_seed, _ = ck.generate_ed25519()
        bad_sig = protocol.build_command(
            b"",
            device_id=device["id"],
            command_id="cmd-badsig-01",
            state=True,
            duration_s=5,
            kid="ed1",
            ed25519_seed=other_seed,
        )
        good = protocol.build_command(
            b"",
            device_id=device["id"],
            command_id="cmd-good-0001",
            state=True,
            duration_s=5,
            kid="ed1",
            ed25519_seed=seed,
        )
        for envelope in (wrong_kid, bad_sig, good, good):
            await env.transport.publish(
                topic, protocol.canonical_json(envelope.model_dump(mode="json"))
            )
        assert sim.rejections == [
            protocol.Rejection.UNKNOWN_KEY,
            protocol.Rejection.BAD_SIGNATURE,
            protocol.Rejection.REPLAY,
        ]
        assert sim.relay_on is True

    async def test_expired_ed25519_command_is_refused(
        self,
        env: Env,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        headers, device, sim, _ = await _setup(env, seeded, auth, session_factory)
        await env.client.post(
            f"/api/devices/{device['id']}/rotate-key", headers=headers, json={"kind": "ed25519"}
        )
        row = await _device_row(session_factory, device["id"])
        seed = bytes.fromhex(decrypt_secret(row.command_private_encrypted or ""))
        old = protocol.build_command(
            b"",
            device_id=device["id"],
            command_id="cmd-old-00001",
            state=True,
            duration_s=5,
            kid="ed1",
            ed25519_seed=seed,
            now=datetime.now(UTC) - timedelta(minutes=5),
        )
        await env.transport.publish(
            topics.cmd_topic(seeded["org_id"], device["id"]),
            protocol.canonical_json(old.model_dump(mode="json")),
        )
        assert sim.rejections == [protocol.Rejection.EXPIRED]

    async def test_ed25519_key_rotation_overlaps_then_retires(
        self,
        env: Env,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        headers, device, sim, _ = await _setup(env, seeded, auth, session_factory)
        for _ in range(2):
            response = await env.client.post(
                f"/api/devices/{device['id']}/rotate-key", headers=headers, json={"kind": "ed25519"}
            )
            assert response.status_code == 200, response.text
        # The second install was signed by ed1 (Ed25519), carrying ed2's public key.
        assert [k.kid for k in sim.ring.ed25519] == ["ed1", "ed2"]
        row = await _device_row(session_factory, device["id"])
        assert row.command_key_id == "ed2" and row.retired_command_key_ids == ["ed1"]
        # The first command signed with ed2 retires ed1 on the device.
        await _send_relay(env, headers, device["id"])
        assert _last_command(env).kid == "ed2"
        assert [k.kid for k in sim.ring.ed25519] == ["ed2"]

    async def test_claim_with_flag_issues_the_public_key(
        self,
        env: Env,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        headers, device, sim, claimed = await _setup(
            env, seeded, auth, session_factory, flags=("feature.device_ed25519",), later=()
        )
        assert "commandPublicKey" in claimed and claimed["commandKeyId"] == "ed1"
        assert sim.ring.require_ed25519
        await _send_relay(env, headers, device["id"])
        assert _last_command(env).alg == "ed25519" and sim.relay_on is True

    async def test_revoke_wipes_the_command_key(
        self,
        env: Env,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        headers, device, _, _ = await _setup(env, seeded, auth, session_factory)
        await env.client.post(
            f"/api/devices/{device['id']}/rotate-key", headers=headers, json={"kind": "ed25519"}
        )
        await env.client.post(f"/api/devices/{device['id']}/revoke", headers=headers)
        row = await _device_row(session_factory, device["id"])
        assert (
            row.command_private_encrypted is None and row.pending_command_private_encrypted is None
        )


# ------------------------------------------------------------------ HMAC rotation over the channel


class TestHmacRotation:
    async def test_rotation_with_overlap_end_to_end(
        self,
        env: Env,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        headers, device, sim, claimed = await _setup(env, seeded, auth, session_factory)
        old_key = bytes.fromhex(claimed["signingKey"])
        response = await env.client.post(
            f"/api/devices/{device['id']}/rotate-key", headers=headers, json={"kind": "hmac"}
        )
        assert response.status_code == 200, response.text
        assert response.json()["kid"] == "k2"
        rotate = _last_command(env)
        # Signed by the CURRENT key, and the new key is not on the wire in the clear.
        assert rotate.action == protocol.ACTION_KEY_ROTATE and rotate.alg is None
        assert protocol.signature_valid(old_key, rotate)
        row = await _device_row(session_factory, device["id"])
        new_key_hex = decrypt_secret(row.pending_signing_key_encrypted or "")
        assert new_key_hex not in env.commands[-1].payload.decode()
        # The device holds both keys and signs with the new one. The cloud still signs with the
        # old key until a report names the new one.
        assert [k.kid for k in sim.ring.hmac] == [None, "k2"]
        assert row.pending_signing_key_id == "k2" and row.signing_key_id is None
        status_out = (
            await env.client.get(f"/api/devices/{device['id']}/keys", headers=headers)
        ).json()
        assert status_out["rotationPending"] is True and status_out["pendingSigningKeyId"] == "k2"
        await _send_relay(env, headers, device["id"])
        assert _last_command(env).alg is None and sim.relay_on is True
        row = await _device_row(session_factory, device["id"])
        assert row.signing_key_id is None  # the ack signed with k2 does not promote it

        # A signed heartbeat naming the new key confirms the rotation.
        await sim.heartbeat()
        row = await _device_row(session_factory, device["id"])
        assert row.signing_key_id == "k2" and row.pending_signing_key_encrypted is None
        assert row.previous_signing_key_id is None and row.previous_key_expires_at is not None
        assert row.pending_rotation_command_id is None and row.key_version == 2
        assert decrypt_secret(row.signing_key_encrypted or "") == new_key_hex

        # From now on commands name the new key. The first one retires the old key on the device.
        await _send_relay(env, headers, device["id"], state=False)
        envelope = _last_command(env)
        assert (envelope.alg, envelope.kid) == ("hmac-sha256", "k2")
        assert [k.kid for k in sim.ring.hmac] == ["k2"]
        assert sim.rejections == []

        # The old key still verifies reports during the overlap (a device that missed the news).
        stale = ck.HmacKey(None, old_key)
        await sim.heartbeat(key=stale)
        async with session_factory() as session:
            device_row = await session.get(Device, device["id"])
            assert device_row is not None and device_row.status.value == "ONLINE"
        actions = await _audit_actions(session_factory)
        assert (
            "device.key_rotation_started" in actions and "device.key_rotation_confirmed" in actions
        )

    async def test_report_signed_with_an_unknown_key_id_does_not_promote(
        self,
        env: Env,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        headers, device, sim, _ = await _setup(env, seeded, auth, session_factory)
        await env.client.post(
            f"/api/devices/{device['id']}/rotate-key", headers=headers, json={"kind": "hmac"}
        )
        forged = ck.HmacKey("k2", bytes([9]) * 32)  # right id, wrong key
        await sim.heartbeat(key=forged)
        row = await _device_row(session_factory, device["id"])
        assert row.pending_signing_key_id == "k2" and row.signing_key_id is None

    async def test_second_rotation_is_refused_while_one_is_pending(
        self,
        env: Env,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        headers, device, _, _ = await _setup(env, seeded, auth, session_factory)
        first = await env.client.post(
            f"/api/devices/{device['id']}/rotate-key", headers=headers, json={"kind": "hmac"}
        )
        second = await env.client.post(
            f"/api/devices/{device['id']}/rotate-key", headers=headers, json={"kind": "hmac"}
        )
        assert first.status_code == 200 and second.status_code == 409

    async def test_a_stale_pending_rotation_can_be_restarted(
        self,
        env: Env,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        headers, device, _, _ = await _setup(env, seeded, auth, session_factory)
        await env.client.post(
            f"/api/devices/{device['id']}/rotate-key", headers=headers, json={"kind": "hmac"}
        )
        async with session_factory() as session:
            await session.execute(
                sa.update(Device)
                .where(Device.id == device["id"])
                .values(pending_rotation_at=datetime.now(UTC) - device_svc.ROTATION_TIMEOUT * 2)
            )
            await session.commit()
        again = await env.client.post(
            f"/api/devices/{device['id']}/rotate-key", headers=headers, json={"kind": "hmac"}
        )
        assert again.status_code == 200

    async def test_device_rejection_clears_the_pending_key(
        self,
        env: Env,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        headers, device, sim, _ = await _setup(
            env, seeded, auth, session_factory, reject_rotation=True
        )
        await env.client.post(
            f"/api/devices/{device['id']}/rotate-key", headers=headers, json={"kind": "hmac"}
        )
        row = await _device_row(session_factory, device["id"])
        assert row.pending_signing_key_encrypted is None and row.signing_key_id is None
        assert "device.key_rotation_failed" in await _audit_actions(session_factory)
        await _send_relay(env, headers, device["id"])  # the old key still works
        assert sim.relay_on is True

    async def test_offline_device_cannot_be_rotated(
        self,
        env: Env,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        headers = await auth(seeded["owner_email"])
        await _enable(session_factory, env.client._app, *FLAGS)  # type: ignore[attr-defined]
        device = await _create(env, headers)
        await _provision(env, headers, device, seeded)  # claimed but never reported: not online
        response = await env.client.post(
            f"/api/devices/{device['id']}/rotate-key", headers=headers, json={"kind": "hmac"}
        )
        assert response.status_code == 409

    async def test_rotation_command_is_signed_and_replay_is_refused(
        self,
        env: Env,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        headers, device, sim, _ = await _setup(env, seeded, auth, session_factory)
        await env.client.post(
            f"/api/devices/{device['id']}/rotate-key", headers=headers, json={"kind": "hmac"}
        )
        await env.transport.publish(env.commands[-1].topic, env.commands[-1].payload)
        assert sim.rejections == [protocol.Rejection.REPLAY]
        assert len(sim.ring.hmac) == 2
        await asyncio.sleep(0)


# ------------------------------------------------------------------ OTA


@pytest.fixture
def ota_signing(monkeypatch: pytest.MonkeyPatch):  # noqa: ANN201
    monkeypatch.setenv("OTA_SIGNING_KEY", OTA_SEED.hex())
    monkeypatch.setenv("OTA_KEY_ID", "ota1")
    config_module.get_settings.cache_clear()
    yield
    monkeypatch.undo()
    config_module.get_settings.cache_clear()


def _release_body(code: int, **kw) -> dict:  # noqa: ANN003
    return {
        "versionCode": code,
        "version": f"1.{code}.0",
        "size": 1_000_000,
        "sha256": "ab" * 32,
        "rollbackCounter": 1,
        "imageUrl": "https://fw.example.com/image.bin",
        **kw,
    }


async def _release(env: Env, staff: dict, code: int, **kw) -> dict:  # noqa: ANN003
    response = await env.client.post(
        "/api/admin/firmware-releases", headers=staff, json=_release_body(code, **kw)
    )
    assert response.status_code == 201, response.text
    return response.json()


def _check(device_id: str, key: ck.HmacKey, version_code: int, ts: int | None = None) -> dict:
    request = ota.OtaCheck(
        device_id=device_id,
        version_code=version_code,
        ts=ts if ts is not None else protocol.epoch(),
        kid=key.kid,
    )
    return protocol.sign_message(key.key, request).model_dump()


class TestOta:
    async def test_routes_are_404_while_the_flag_is_off(
        self,
        env: Env,
        seeded: dict,
        auth,
        ota_signing,  # noqa: ANN001
    ) -> None:
        staff = await auth(seeded["staff_email"])
        response = await env.client.get("/api/admin/firmware-releases", headers=staff)
        assert response.status_code == 404

    async def test_only_platform_staff_manage_releases(
        self,
        env: Env,
        seeded: dict,
        auth,
        session_factory,
        ota_signing,  # noqa: ANN001
    ) -> None:
        await _enable(session_factory, env.client._app, "feature.ota")  # type: ignore[attr-defined]
        owner = await auth(seeded["owner_email"])
        for method, path in (("GET", ""), ("POST", "")):
            response = await env.client.request(
                method,
                f"/api/admin/firmware-releases{path}",
                headers=owner,
                json=_release_body(5) if method == "POST" else None,
            )
            assert response.status_code == 403

    async def test_release_is_signed_and_verifies_like_a_device(
        self,
        env: Env,
        seeded: dict,
        auth,
        session_factory,
        ota_signing,  # noqa: ANN001
    ) -> None:
        await _enable(session_factory, env.client._app, "feature.ota")  # type: ignore[attr-defined]
        staff = await auth(seeded["staff_email"])
        release = await _release(env, staff, 5, rolloutPct=50, minVersionCode=2)
        async with session_factory() as session:
            row = await session.get(FirmwareRelease, release["id"])
            assert row is not None
        keys = {"ota1": ck.public_from_seed(OTA_SEED)}
        context = ota.OtaContext(idle_and_safe=True, current_version_code=4, rollback_counter=1)
        assert ota.evaluate_ota(row.manifest_text, row.signature, keys, context)[0] in (
            ota.OtaDecision.ACCEPT,
            ota.OtaDecision.NOT_IN_ROLLOUT,
        )
        tampered = row.manifest_text.replace("1000000", "9999999")
        decision, _ = ota.evaluate_ota(tampered, row.signature, keys, context)
        assert decision is ota.OtaDecision.BAD_SIGNATURE
        assert OTA_SEED.hex() not in row.manifest_text

    async def test_versions_must_increase(
        self,
        env: Env,
        seeded: dict,
        auth,
        session_factory,
        ota_signing,  # noqa: ANN001
    ) -> None:
        await _enable(session_factory, env.client._app, "feature.ota")  # type: ignore[attr-defined]
        staff = await auth(seeded["staff_email"])
        await _release(env, staff, 5, rollbackCounter=2)
        same = await env.client.post(
            "/api/admin/firmware-releases", headers=staff, json=_release_body(5)
        )
        lower_counter = await env.client.post(
            "/api/admin/firmware-releases",
            headers=staff,
            json=_release_body(6, rollbackCounter=1),
        )
        assert same.status_code == 409 and lower_counter.status_code == 409

    async def test_signing_needs_a_configured_key(
        self,
        env: Env,
        seeded: dict,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        await _enable(session_factory, env.client._app, "feature.ota")  # type: ignore[attr-defined]
        staff = await auth(seeded["staff_email"])
        config_module.get_settings.cache_clear()
        response = await env.client.post(
            "/api/admin/firmware-releases", headers=staff, json=_release_body(5)
        )
        assert response.status_code == 409

    async def test_list_is_keyset_paginated(
        self,
        env: Env,
        seeded: dict,
        auth,
        session_factory,
        ota_signing,  # noqa: ANN001
    ) -> None:
        await _enable(session_factory, env.client._app, "feature.ota")  # type: ignore[attr-defined]
        staff = await auth(seeded["staff_email"])
        for code in range(5, 10):
            await _release(env, staff, code)
        seen: list[str] = []
        cursor = None
        for _ in range(5):
            params: dict = {"limit": 2}
            if cursor:
                params["cursor"] = cursor
            page = (
                await env.client.get("/api/admin/firmware-releases", headers=staff, params=params)
            ).json()
            seen += [r["id"] for r in page["items"]]
            cursor = page["nextCursor"]
            if cursor is None:
                break
        assert len(seen) == 5 and len(set(seen)) == 5

    async def test_device_check_offers_the_newest_release(
        self,
        env: Env,
        seeded: dict,
        auth,
        session_factory,
        ota_signing,  # noqa: ANN001
    ) -> None:
        headers, device, sim, _ = await _setup(
            env, seeded, auth, session_factory, flags=("feature.ota",)
        )
        staff = await auth(seeded["staff_email"])
        release = await _release(env, staff, 5)
        response = await env.client.post(
            "/api/devices/ota-check", json=_check(device["id"], sim.signer, 4)
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["decision"] == "offer"
        keys = {"ota1": ck.public_from_seed(OTA_SEED)}
        verdict, _ = ota.evaluate_ota(
            body["offer"]["manifest"],
            body["offer"]["signature"],
            keys,
            ota.OtaContext(idle_and_safe=True, current_version_code=4, rollback_counter=1),
        )
        assert verdict is ota.OtaDecision.ACCEPT
        up_to_date = await env.client.post(
            "/api/devices/ota-check", json=_check(device["id"], sim.signer, 5)
        )
        assert up_to_date.json() == {"decision": "up_to_date", "offer": None}
        assert "device.ota_offered" in await _audit_actions(session_factory)
        assert release["status"] == "active"

    async def test_device_check_rejects_forgery_and_staleness(
        self,
        env: Env,
        seeded: dict,
        auth,
        session_factory,
        ota_signing,  # noqa: ANN001
    ) -> None:
        _, device, sim, _ = await _setup(env, seeded, auth, session_factory, flags=("feature.ota",))
        wrong_key = ck.HmacKey(None, bytes([5]) * 32)
        for payload in (
            _check(device["id"], wrong_key, 4),
            _check(device["id"], sim.signer, 4, ts=protocol.epoch() - 3600),
            _check("dev_missing", sim.signer, 4),
        ):
            response = await env.client.post("/api/devices/ota-check", json=payload)
            assert response.status_code == 404

    async def test_kill_switch_stops_offers(
        self,
        env: Env,
        seeded: dict,
        auth,
        session_factory,
        ota_signing,  # noqa: ANN001
    ) -> None:
        _, device, sim, _ = await _setup(env, seeded, auth, session_factory, flags=("feature.ota",))
        staff = await auth(seeded["staff_email"])
        await _release(env, staff, 5)
        async with session_factory() as session:
            await session.execute(
                sa.text("UPDATE feature_flags SET enabled = 0 WHERE key = 'kill.ota'")
            )
            await session.commit()
        env.client._app.state.flags.invalidate()  # type: ignore[attr-defined]
        response = await env.client.post(
            "/api/devices/ota-check", json=_check(device["id"], sim.signer, 4)
        )
        assert response.json() == {"decision": "halted", "offer": None}

    async def test_halt_and_resume(
        self,
        env: Env,
        seeded: dict,
        auth,
        session_factory,
        ota_signing,  # noqa: ANN001
    ) -> None:
        _, device, sim, _ = await _setup(env, seeded, auth, session_factory, flags=("feature.ota",))
        staff = await auth(seeded["staff_email"])
        release = await _release(env, staff, 5)
        halt = await env.client.post(
            f"/api/admin/firmware-releases/{release['id']}/halt", headers=staff
        )
        assert halt.status_code == 200
        check = await env.client.post(
            "/api/devices/ota-check", json=_check(device["id"], sim.signer, 4)
        )
        assert check.json()["decision"] == "up_to_date"
        await env.client.post(f"/api/admin/firmware-releases/{release['id']}/resume", headers=staff)
        check = await env.client.post(
            "/api/devices/ota-check", json=_check(device["id"], sim.signer, 4)
        )
        assert check.json()["decision"] == "offer"

    async def test_rollback_reships_the_old_image_as_a_higher_version(
        self,
        env: Env,
        seeded: dict,
        auth,
        session_factory,
        ota_signing,  # noqa: ANN001
    ) -> None:
        _, device, sim, _ = await _setup(env, seeded, auth, session_factory, flags=("feature.ota",))
        staff = await auth(seeded["staff_email"])
        good = await _release(env, staff, 5)
        bad = await _release(env, staff, 6, sha256="cd" * 32, rollbackCounter=2)
        response = await env.client.post(
            f"/api/admin/firmware-releases/{good['id']}/rollback", headers=staff
        )
        assert response.status_code == 201, response.text
        rolled = response.json()
        assert rolled["versionCode"] == 7 and rolled["sha256"] == good["sha256"]
        assert rolled["rollbackCounter"] == 2 and rolled["rollbackOfId"] == good["id"]
        listing = (
            await env.client.get(
                "/api/admin/firmware-releases", headers=staff, params={"status": "halted"}
            )
        ).json()
        assert [r["id"] for r in listing["items"]] == [bad["id"]]
        check = await env.client.post(
            "/api/devices/ota-check", json=_check(device["id"], sim.signer, 6)
        )
        assert check.json()["decision"] == "offer"
        assert protocol_manifest(check.json())["version_code"] == 7

    async def test_rollback_from_a_halted_release_is_refused(
        self,
        env: Env,
        seeded: dict,
        auth,
        session_factory,
        ota_signing,  # noqa: ANN001
    ) -> None:
        await _setup(env, seeded, auth, session_factory, flags=("feature.ota",))
        staff = await auth(seeded["staff_email"])
        bad = await _release(env, staff, 5)
        newest = await _release(env, staff, 6, sha256="cd" * 32)
        await env.client.post(f"/api/admin/firmware-releases/{bad['id']}/halt", headers=staff)
        response = await env.client.post(
            f"/api/admin/firmware-releases/{bad['id']}/rollback", headers=staff
        )
        assert response.status_code == 409
        listing = (await env.client.get("/api/admin/firmware-releases", headers=staff)).json()
        # Nothing was created and the newer release was not halted by the refused attempt.
        assert sorted(r["versionCode"] for r in listing["items"]) == [5, 6]
        assert {r["id"]: r["status"] for r in listing["items"]}[newest["id"]] == "active"

    def test_version_code_preview_rejects_colliding_fields(self) -> None:
        from types import SimpleNamespace

        from app.routers.ota import _version_code_of

        def code(v: str) -> int:
            return _version_code_of(SimpleNamespace(firmware_version=v))  # type: ignore[arg-type]

        assert code("1.2.3") == 10203
        assert code("1.100.0") == 0
        assert code("1.0.100") == 0
        assert code("1.99.99") == 19999

    async def test_pin_is_per_org_and_audited(
        self,
        env: Env,
        seeded: dict,
        auth,
        session_factory,
        ota_signing,  # noqa: ANN001
    ) -> None:
        headers, device, sim, _ = await _setup(
            env, seeded, auth, session_factory, flags=("feature.ota",)
        )
        staff = await auth(seeded["staff_email"])
        first = await _release(env, staff, 5)
        await _release(env, staff, 6)
        pin = await env.client.put(
            f"/api/devices/{device['id']}/ota-pin", headers=headers, json={"releaseId": first["id"]}
        )
        assert pin.status_code == 200 and pin.json()["release"]["id"] == first["id"]
        check = await env.client.post(
            "/api/devices/ota-check", json=_check(device["id"], sim.signer, 4)
        )
        assert check.json()["decision"] == "offer"
        assert protocol_manifest(check.json())["version_code"] == 5

        intruder = await auth(seeded["intruder_email"])
        for method, path, body in (
            ("PUT", "/ota-pin", {"releaseId": first["id"]}),
            ("GET", "/ota", None),
        ):
            response = await env.client.request(
                method, f"/api/devices/{device['id']}{path}", headers=intruder, json=body
            )
            assert response.status_code == 404
        member = await auth(seeded["member_email"])
        denied = await env.client.put(
            f"/api/devices/{device['id']}/ota-pin", headers=member, json={"releaseId": None}
        )
        assert denied.status_code == 403
        cleared = await env.client.put(
            f"/api/devices/{device['id']}/ota-pin", headers=headers, json={"releaseId": None}
        )
        assert cleared.json()["pinnedReleaseId"] is None
        assert "device.ota_pinned" in await _audit_actions(session_factory)

    async def test_staged_rollout_share(
        self,
        env: Env,
        seeded: dict,
        auth,
        session_factory,
        ota_signing,  # noqa: ANN001
    ) -> None:
        _, device, sim, _ = await _setup(env, seeded, auth, session_factory, flags=("feature.ota",))
        staff = await auth(seeded["staff_email"])
        await _release(env, staff, 5, rolloutPct=0)
        zero = await env.client.post(
            "/api/devices/ota-check", json=_check(device["id"], sim.signer, 4)
        )
        assert zero.json()["decision"] == "not_in_rollout"
        await _release(env, staff, 6, rolloutPct=100)
        full = await env.client.post(
            "/api/devices/ota-check", json=_check(device["id"], sim.signer, 4)
        )
        assert protocol_manifest(full.json())["version_code"] == 6

    async def test_pin_to_a_halted_release_is_refused(
        self,
        env: Env,
        seeded: dict,
        auth,
        session_factory,
        ota_signing,  # noqa: ANN001
    ) -> None:
        headers, device, _, _ = await _setup(
            env, seeded, auth, session_factory, flags=("feature.ota",)
        )
        staff = await auth(seeded["staff_email"])
        release = await _release(env, staff, 5)
        await env.client.post(f"/api/admin/firmware-releases/{release['id']}/halt", headers=staff)
        pin = await env.client.put(
            f"/api/devices/{device['id']}/ota-pin",
            headers=headers,
            json={"releaseId": release["id"]},
        )
        assert pin.status_code == 409
        missing = await env.client.put(
            f"/api/devices/{device['id']}/ota-pin", headers=headers, json={"releaseId": "fwr_nope"}
        )
        assert missing.status_code == 409


def protocol_manifest(body: dict) -> dict:
    return json.loads(body["offer"]["manifest"])


def test_connector_key_distribution_lists_public_keys_only() -> None:
    from app.services.connectors import _command_key_entries

    device = Device(
        id="dev_x",
        org_id="org_x",
        command_key_id="ed1",
        command_public_key="ab" * 32,
        pending_command_key_id="ed2",
        pending_command_public_key="cd" * 32,
        command_private_encrypted="secret-material",
    )
    entries = _command_key_entries(device)
    assert [(e.kid, e.public_key) for e in entries] == [("ed1", "ab" * 32), ("ed2", "cd" * 32)]
    assert "secret-material" not in repr(entries)
