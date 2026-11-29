"""Connector command channel, state upload and frame upload. SQLite, fakes for Redis and S3."""

from __future__ import annotations

import asyncio
import hashlib
import json
import struct
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from conftest import TEST_KEY
from httpx import AsyncClient
from visionpilot_core import connector as proto
from visionpilot_core.actions.relay import set_relay_dispatcher
from visionpilot_core.crypto import encrypt_secret
from visionpilot_core.devices import protocol, topics
from visionpilot_core.enums import SourceKind, SourceStatus

from app.models import (
    CameraSource,
    Connector,
    ConnectorClip,
    ConnectorCommand,
    Device,
    Trigger,
)
from app.services.devices import DeviceService
from app.services.flags import ensure_defaults
from app.services.mqtt import FakeTransport


def fake_jpeg(width: int = 64, height: int = 48) -> bytes:
    sof = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, height, width, 1) + b"\x01\x11\x00"
    return b"\xff\xd8" + sof + b"\xff\xd9"


class FakeBus:
    def __init__(self) -> None:
        self.published: list[tuple[str, object]] = []
        self.seen: set[str] = set()
        self.client = self
        self.counters: dict[str, int] = {}

    async def incr(self, key: str) -> int:
        self.counters[key] = self.counters.get(key, 0) + 1
        return self.counters[key]

    async def expire(self, key: str, seconds: int) -> bool:
        return True

    async def set(self, key: str, value: object, nx: bool = False, ex: int | None = None):  # noqa: ANN201
        if nx and key in self.seen:
            return None
        self.seen.add(key)
        return True

    async def publish(self, stream: str, payload: object) -> str:
        self.published.append((stream, payload))
        return "1-0"


class FakeStorage:
    def __init__(self) -> None:
        self.puts: dict[str, bytes] = {}

    async def put_bytes(self, key: str, body: bytes, content_type: str) -> None:
        self.puts[key] = body


@pytest.fixture
async def env(client: AsyncClient, session_factory, seeded, auth):  # noqa: ANN001, ANN201
    app = client._app  # type: ignore[attr-defined]
    async with session_factory() as session:
        await ensure_defaults(session)
        await session.execute(
            sa.text(
                "UPDATE feature_flags SET enabled = 1 WHERE key IN "
                "('feature.devices','feature.relay_actions','feature.connector')"
            )
        )
        await session.commit()
    app.state.flags.invalidate()
    transport = FakeTransport()
    service = DeviceService(transport, app.state.flags, ack_timeout=3.0, command_ttl=30)
    app.state.devices = service
    app.state.bus = FakeBus()
    app.state.storage = FakeStorage()
    set_relay_dispatcher(service)
    headers = await auth(seeded["owner_email"])
    created = (await client.post("/api/connectors", json={"name": "Site"}, headers=headers)).json()
    claimed = (await client.post("/api/connectors/claim", json={"token": created["token"]})).json()
    yield {
        "client": client,
        "headers": headers,
        "service": service,
        "transport": transport,
        "claimed": claimed,
        "key": bytes.fromhex(claimed["signingKey"]),
        "cid": claimed["connectorId"],
        "org": seeded["org_id"],
        "bus": app.state.bus,
        "storage": app.state.storage,
    }
    set_relay_dispatcher(None)


def _poll_body(env: dict, ts: int | None = None, key: bytes | None = None) -> dict:
    poll = proto.sign_request(
        key or env["key"],
        proto.CommandPoll(connector_id=env["cid"], ts=ts or protocol.epoch()),
    )
    return poll.model_dump(mode="json")


async def _bound_device(env: dict, session_factory) -> tuple[str, bytes]:  # noqa: ANN001
    created = await env["client"].post(
        "/api/devices",
        headers=env["headers"],
        json={"name": "Gate", "failSafeState": False, "connectorId": env["cid"]},
    )
    assert created.status_code == 201, created.text
    assert created.json()["connectorId"] == env["cid"]
    device_id = created.json()["id"]
    token = (
        await env["client"].post(f"/api/devices/{device_id}/provision", headers=env["headers"])
    ).json()["token"]
    creds = (await env["client"].post("/api/devices/claim", json={"token": token})).json()
    key = bytes.fromhex(creds["signingKey"])
    report = protocol.build_state_report(key, device_id=device_id, relay_on=False)
    await env["service"].handle_message(
        topics.topic(env["org"], device_id, topics.HEARTBEAT), report.model_dump_json().encode()
    )
    return device_id, key


class TestCommandChannel:
    async def test_command_reaches_connector_once_and_ack_returns_through_state(
        self, env, session_factory, seeded
    ) -> None:  # noqa: ANN001
        device_id, dev_key = await _bound_device(env, session_factory)
        dispatch = asyncio.create_task(
            env["service"].dispatch(
                org_id=env["org"],
                device_id=device_id,
                state=True,
                duration_s=10,
                command_id="command-0001",
                event_id=None,
            )
        )
        commands: list[dict] = []
        for _ in range(40):
            await asyncio.sleep(0.05)
            reply = await env["client"].post(
                "/api/connectors/commands/poll",
                json=_poll_body(env, protocol.epoch() + len(commands) + _),
            )
            assert reply.status_code == 200, reply.text
            commands = reply.json()["commands"]
            if commands:
                break
        assert len(commands) == 1
        # No cloud broker publish happened.
        assert not [m for m in env["transport"].published if m.topic.endswith("/cmd")]
        envelope = protocol.parse_command(commands[0]["payload"])
        assert envelope is not None
        assert (
            protocol.verify_command(
                dev_key, envelope, expected_device_id=device_id, nonces=protocol.NonceWindow()
            )
            is None
        )

        ack = protocol.build_ack(
            dev_key,
            device_id=device_id,
            command_id="command-0001",
            accepted=True,
            state=True,
        )
        batch = proto.sign_request(
            env["key"],
            proto.StateBatch(
                connector_id=env["cid"],
                ts=protocol.epoch() + 20,
                items=[
                    proto.StateUpload(
                        topic=topics.topic(env["org"], device_id, topics.ACK),
                        payload=ack.model_dump_json(),
                        received_at=protocol.epoch(),
                    )
                ],
            ),
        )
        response = await env["client"].post(
            "/api/connectors/state", json=batch.model_dump(mode="json")
        )
        assert response.status_code == 200, response.text
        assert response.json()["accepted"] == 1
        outcome = await asyncio.wait_for(dispatch, timeout=5)
        assert outcome.ok is True

        # Delivered at most once: a later poll returns nothing.
        again = await env["client"].post(
            "/api/connectors/commands/poll", json=_poll_body(env, protocol.epoch() + 60)
        )
        assert again.json()["commands"] == []

    async def test_expired_commands_are_not_returned(self, env, session_factory, seeded) -> None:  # noqa: ANN001
        device_id, _ = await _bound_device(env, session_factory)
        async with session_factory() as session:
            session.add(
                ConnectorCommand(
                    connector_id=env["cid"],
                    org_id=env["org"],
                    device_id=device_id,
                    command_id="old",
                    payload="{}",
                    expires_at=datetime.now(UTC) - timedelta(seconds=5),
                )
            )
            await session.commit()
        reply = await env["client"].post("/api/connectors/commands/poll", json=_poll_body(env))
        assert reply.json()["commands"] == []

    async def test_poll_rejects_replay_bad_key_and_revoked(self, env) -> None:  # noqa: ANN001
        body = _poll_body(env)
        assert (
            await env["client"].post("/api/connectors/commands/poll", json=body)
        ).status_code == 200
        assert (
            await env["client"].post("/api/connectors/commands/poll", json=body)
        ).status_code == 401
        other = _poll_body(env, ts=protocol.epoch() + 5, key=b"\x01" * 32)
        assert (
            await env["client"].post("/api/connectors/commands/poll", json=other)
        ).status_code == 401
        revoke = await env["client"].post(
            f"/api/connectors/{env['cid']}/revoke", headers=env["headers"]
        )
        assert revoke.status_code == 200
        later = _poll_body(env, ts=protocol.epoch() + 9)
        assert (
            await env["client"].post("/api/connectors/commands/poll", json=later)
        ).status_code == 401

    async def test_poll_reply_is_signed_for_the_request(self, env) -> None:  # noqa: ANN001
        body = _poll_body(env)
        data = (await env["client"].post("/api/connectors/commands/poll", json=body)).json()
        reply = proto.CommandPollReply.model_validate(data)
        assert (
            proto.verify_response(
                env["key"], reply, expected_connector_id=env["cid"], request_ts=body["ts"]
            )
            is None
        )

    async def test_flag_off_answers_401(self, env, session_factory) -> None:  # noqa: ANN001
        async with session_factory() as session:
            await session.execute(
                sa.text("UPDATE feature_flags SET enabled = 0 WHERE key = 'feature.connector'")
            )
            await session.commit()
        env["client"]._app.state.flags.invalidate()  # type: ignore[attr-defined]
        response = await env["client"].post("/api/connectors/commands/poll", json=_poll_body(env))
        assert response.status_code == 401

    async def test_device_must_belong_to_the_org_connector(self, env, session_factory) -> None:  # noqa: ANN001
        response = await env["client"].post(
            "/api/devices",
            headers=env["headers"],
            json={"name": "x", "connectorId": "con_missing"},
        )
        assert response.status_code == 400


class TestStateUpload:
    async def test_items_for_devices_not_bound_to_this_connector_are_dropped(
        self, env, session_factory
    ) -> None:  # noqa: ANN001
        async with session_factory() as session:
            device = Device(
                org_id=env["org"],
                name="Cloud only",
                transport="MQTT",
                address="",
                config={},
            )
            session.add(device)
            await session.commit()
            foreign = device.id
        batch = proto.sign_request(
            env["key"],
            proto.StateBatch(
                connector_id=env["cid"],
                ts=protocol.epoch(),
                items=[
                    proto.StateUpload(
                        topic=topics.topic(env["org"], foreign, topics.STATE),
                        payload="{}",
                        received_at=1,
                    ),
                    proto.StateUpload(
                        topic=topics.topic("org_other", foreign, topics.STATE),
                        payload="{}",
                        received_at=1,
                    ),
                    proto.StateUpload(topic="junk", payload="{}", received_at=1),
                ],
            ),
        )
        response = await env["client"].post(
            "/api/connectors/state", json=batch.model_dump(mode="json")
        )
        assert response.status_code == 200
        assert response.json()["accepted"] == 0

    async def test_forged_state_for_a_bound_device_fails_the_device_signature(
        self, env, session_factory
    ) -> None:  # noqa: ANN001
        device_id, _ = await _bound_device(env, session_factory)
        forged = protocol.build_state_report(b"\x09" * 32, device_id=device_id, relay_on=True)
        batch = proto.sign_request(
            env["key"],
            proto.StateBatch(
                connector_id=env["cid"],
                ts=protocol.epoch() + 50,
                items=[
                    proto.StateUpload(
                        topic=topics.topic(env["org"], device_id, topics.STATE),
                        payload=forged.model_dump_json(),
                        received_at=1,
                    )
                ],
            ),
        )
        response = await env["client"].post(
            "/api/connectors/state", json=batch.model_dump(mode="json")
        )
        assert response.status_code == 200
        async with session_factory() as session:
            device = (
                await session.execute(sa.select(Device).where(Device.id == device_id))
            ).scalar_one()
            assert device.last_state_on is not True

    async def test_report_queued_through_a_long_outage_is_accepted_via_attested_time(
        self, env, session_factory
    ) -> None:  # noqa: ANN001
        device_id, key = await _bound_device(env, session_factory)
        heard = datetime.now(UTC) - timedelta(minutes=30)
        async with session_factory() as session:
            await session.execute(
                sa.update(Device).where(Device.id == device_id).values(last_report_ts=None)
            )
            await session.commit()
        report = protocol.build_state_report(key, device_id=device_id, relay_on=True, now=heard)
        topic = topics.topic(env["org"], device_id, topics.STATE)

        def batch(received_at: int, payload: str, offset: int = 0) -> dict:
            signed = proto.sign_request(
                env["key"],
                proto.StateBatch(
                    connector_id=env["cid"],
                    ts=protocol.epoch() + offset,
                    items=[
                        proto.StateUpload(topic=topic, payload=payload, received_at=received_at)
                    ],
                ),
            )
            return signed.model_dump(mode="json")

        async def relay_on() -> bool | None:
            async with session_factory() as session:
                return (
                    await session.execute(
                        sa.select(Device.last_state_on).where(Device.id == device_id)
                    )
                ).scalar_one()

        # Claiming a receive time of "now" does not make a 30 minute old report fresh.
        stale = await env["client"].post(
            "/api/connectors/state", json=batch(protocol.epoch(), report.model_dump_json())
        )
        assert stale.status_code == 200
        assert await relay_on() is not True
        # The honest receive time (30 minutes ago) is within the cap and the report is applied.
        ok = await env["client"].post(
            "/api/connectors/state",
            json=batch(int(heard.timestamp()), report.model_dump_json(), 2),
        )
        assert ok.status_code == 200
        assert await relay_on() is True

    async def test_attested_time_older_than_the_cap_is_ignored(self, env) -> None:  # noqa: ANN001
        from app.routers.connectors import MAX_QUEUED_STATE_AGE, _attested_time

        now = datetime.now(UTC)
        assert _attested_time(int(now.timestamp()) - 600, now) is not None
        assert _attested_time(int(now.timestamp()) - MAX_QUEUED_STATE_AGE - 5, now) is None
        assert _attested_time(int(now.timestamp()) + 3600, now) is None

    async def test_unsigned_batch_is_rejected(self, env) -> None:  # noqa: ANN001
        body = proto.StateBatch(connector_id=env["cid"], ts=protocol.epoch(), items=[]).model_dump(
            mode="json"
        )
        assert (await env["client"].post("/api/connectors/state", json=body)).status_code == 401


async def _frame_source(env: dict, session_factory, *, trigger: bool = True) -> str:  # noqa: ANN001
    async with session_factory() as session:
        source = CameraSource(
            org_id=env["org"],
            name="Dock",
            kind=SourceKind.CONNECTOR,
            status=SourceStatus.ONLINE,
            connector_id=env["cid"],
            encrypted_url=encrypt_secret("rtsp://10.0.0.5/s", TEST_KEY),
            redacted_url="rtsp://10.0.0.5/s",
        )
        session.add(source)
        await session.flush()
        if trigger:
            session.add(
                Trigger(
                    org_id=env["org"],
                    source_id=source.id,
                    name="t",
                    preset_id="person_detected",
                    config={},
                )
            )
        await session.commit()
        return source.id


def _frame_headers(env: dict, source_id: str, body: bytes, **kw) -> dict[str, str]:  # noqa: ANN003
    ts = kw.get("ts", protocol.epoch())
    motion = kw.get("motion", 0.4)
    signature = proto.frame_signature(
        kw.get("key", env["key"]),
        connector_id=env["cid"],
        source_id=source_id,
        ts=ts,
        body=body,
        motion=motion,
    )
    return {
        proto.FRAME_HEADER_CONNECTOR: env["cid"],
        proto.FRAME_HEADER_TS: str(ts),
        proto.FRAME_HEADER_SIGNATURE: signature,
        proto.FRAME_HEADER_MOTION: str(motion),
        proto.FRAME_HEADER_SHA256: hashlib.sha256(body).hexdigest(),
    }


class TestFrameUpload:
    async def test_signed_frame_is_stored_and_published(self, env, session_factory) -> None:  # noqa: ANN001
        source_id = await _frame_source(env, session_factory)
        body = fake_jpeg(64, 48)
        response = await env["client"].post(
            f"/api/connectors/frames/{source_id}",
            content=body,
            headers=_frame_headers(env, source_id, body),
        )
        assert response.status_code == 202, response.text
        assert response.json()["accepted"] is True
        assert list(env["storage"].puts.values()) == [body]
        stream, message = env["bus"].published[0]
        assert stream == "vp:candidates"
        assert (message.frame_width, message.frame_height) == (64, 48)  # type: ignore[attr-defined]
        assert message.org_id == env["org"]  # type: ignore[attr-defined]

    async def test_frames_signed_in_the_same_second_get_distinct_keys(
        self, env, session_factory
    ) -> None:  # noqa: ANN001
        source_id = await _frame_source(env, session_factory)
        url = f"/api/connectors/frames/{source_id}"
        ts = protocol.epoch()
        for i in range(3):
            body = fake_jpeg() + bytes([i]) * 2
            response = await env["client"].post(
                url, content=body, headers=_frame_headers(env, source_id, body, ts=ts)
            )
            assert response.status_code == 202, response.text
        assert len(env["storage"].puts) == 3
        assert len({m.frame_key for _, m in env["bus"].published}) == 3  # type: ignore[attr-defined]

    async def test_stale_frame_is_refused_before_the_body_is_read(
        self, env, session_factory, monkeypatch
    ) -> None:  # noqa: ANN001
        from app.routers import connectors as router

        async def boom(*a, **k):  # noqa: ANN002, ANN003, ANN202
            raise AssertionError("body must not be read")

        monkeypatch.setattr(router, "_read_capped", boom)
        source_id = await _frame_source(env, session_factory)
        body = fake_jpeg()
        stale = _frame_headers(env, source_id, body, ts=protocol.epoch() - 3600)
        response = await env["client"].post(
            f"/api/connectors/frames/{source_id}", content=body, headers=stale
        )
        assert response.status_code == 401

    async def test_replayed_frame_is_refused(self, env, session_factory) -> None:  # noqa: ANN001
        source_id = await _frame_source(env, session_factory)
        body = fake_jpeg()
        headers = _frame_headers(env, source_id, body)
        url = f"/api/connectors/frames/{source_id}"
        assert (await env["client"].post(url, content=body, headers=headers)).status_code == 202
        assert (await env["client"].post(url, content=body, headers=headers)).status_code == 401

    async def test_bad_signature_tampered_body_and_foreign_source_are_refused(
        self, env, session_factory, seeded
    ) -> None:  # noqa: ANN001
        source_id = await _frame_source(env, session_factory)
        body = fake_jpeg()
        url = f"/api/connectors/frames/{source_id}"
        bad_key = _frame_headers(env, source_id, body, key=b"\x02" * 32)
        assert (await env["client"].post(url, content=body, headers=bad_key)).status_code == 401
        good = _frame_headers(env, source_id, body)
        tampered = body + b"x"
        assert (await env["client"].post(url, content=tampered, headers=good)).status_code == 401
        # A camera that is not assigned to this connector.
        other = f"/api/connectors/frames/{seeded['source_id']}"
        headers = _frame_headers(env, seeded["source_id"], body)
        assert (await env["client"].post(other, content=body, headers=headers)).status_code == 401
        stale = _frame_headers(env, source_id, body, ts=protocol.epoch() - 3600)
        assert (await env["client"].post(url, content=body, headers=stale)).status_code == 401
        assert env["bus"].published == []

    async def test_bad_signature_or_digest_is_refused_before_the_body_is_read(
        self, env, session_factory, monkeypatch
    ) -> None:  # noqa: ANN001
        from app.routers import connectors as router

        reads: list[int] = []
        original = router._read_capped

        async def spy(request, limit):  # noqa: ANN001, ANN202
            reads.append(limit)
            return await original(request, limit)

        monkeypatch.setattr(router, "_read_capped", spy)
        source_id = await _frame_source(env, session_factory)
        url = f"/api/connectors/frames/{source_id}"
        body = b"\xff\xd8" + b"0" * 100
        client = env["client"]
        # Wrong key.
        bad = _frame_headers(env, source_id, body, key=b"\x02" * 32)
        assert (await client.post(url, content=body, headers=bad)).status_code == 401
        # Missing or malformed digest header.
        headers = _frame_headers(env, source_id, body)
        del headers[proto.FRAME_HEADER_SHA256]
        assert (await client.post(url, content=body, headers=headers)).status_code == 401
        # Declared size over the cap: refused from the header, nothing read.
        huge = b"\xff\xd8" + b"0" * (proto.MAX_FRAME_BYTES + 10)
        response = await client.post(
            url, content=huge, headers=_frame_headers(env, source_id, huge)
        )
        assert response.status_code == 413
        assert reads == []
        # Valid signature but the body does not match the signed digest: read, then refused.
        other = b"\xff\xd8" + b"1" * 100
        mismatch = _frame_headers(env, source_id, body)
        assert (await client.post(url, content=other, headers=mismatch)).status_code == 401
        assert env["bus"].published == []

    async def test_streamed_body_over_the_cap_stops_at_the_cap(self) -> None:
        from app.routers.connectors import _read_capped

        class Fake:
            headers: dict[str, str] = {}  # noqa: RUF012

            async def stream(self):  # noqa: ANN202
                for _ in range(10):
                    yield b"x" * 300

        assert await _read_capped(Fake(), 1000) is None  # type: ignore[arg-type]
        assert len(await _read_capped(Fake(), 5000) or b"") == 3000  # type: ignore[arg-type]

    async def test_non_jpeg_and_oversize_are_refused(self, env, session_factory) -> None:  # noqa: ANN001
        source_id = await _frame_source(env, session_factory)
        url = f"/api/connectors/frames/{source_id}"
        junk = b"not a jpeg at all"
        response = await env["client"].post(
            url, content=junk, headers=_frame_headers(env, source_id, junk)
        )
        assert response.status_code == 415
        huge = b"\xff\xd8" + b"0" * (proto.MAX_FRAME_BYTES + 10)
        response = await env["client"].post(
            url, content=huge, headers=_frame_headers(env, source_id, huge)
        )
        assert response.status_code == 413

    async def test_no_active_trigger_means_nothing_is_stored(self, env, session_factory) -> None:  # noqa: ANN001
        source_id = await _frame_source(env, session_factory, trigger=False)
        body = fake_jpeg()
        response = await env["client"].post(
            f"/api/connectors/frames/{source_id}",
            content=body,
            headers=_frame_headers(env, source_id, body),
        )
        assert response.status_code == 202
        assert response.json()["accepted"] is False
        assert env["storage"].puts == {} and env["bus"].published == []

    async def test_store_down_fails_closed(self, env, session_factory) -> None:  # noqa: ANN001
        source_id = await _frame_source(env, session_factory)

        async def boom(*a, **k):  # noqa: ANN002, ANN003, ANN202
            raise ConnectionError

        env["bus"].set = boom
        body = fake_jpeg()
        response = await env["client"].post(
            f"/api/connectors/frames/{source_id}",
            content=body,
            headers=_frame_headers(env, source_id, body),
        )
        assert response.status_code == 503


async def test_claim_returns_org_id(env) -> None:  # noqa: ANN001
    assert env["claimed"]["orgId"] == env["org"]
    assert isinstance(Connector.last_poll_ts, object)


# ---------------------------------------------------------------- key distribution and clips


async def _enable(session_factory, app, *keys: str) -> None:  # noqa: ANN001
    async with session_factory() as session:
        for key in keys:
            await session.execute(
                sa.text("UPDATE feature_flags SET enabled = 1 WHERE key = :k"), {"k": key}
            )
        await session.commit()
    app.state.flags.invalidate()


def _keys_request(env: dict, after: str = "", ts: int | None = None, key: bytes | None = None):  # noqa: ANN202
    return proto.sign_request(
        key or env["key"],
        proto.DeviceKeysRequest(connector_id=env["cid"], ts=ts or protocol.epoch(), after=after),
    ).model_dump(mode="json")


def _open(env: dict, reply: proto.DeviceKeysReply) -> dict[str, list[bytes]]:
    out: dict[str, list[bytes]] = {}
    for entry in reply.keys:
        keys = [
            proto.unwrap_device_key(
                env["key"],
                entry.wrapped,
                connector_id=env["cid"],
                device_id=entry.device_id,
                version=entry.version,
            )
        ]
        if entry.previous_wrapped:
            keys.append(
                proto.unwrap_device_key(
                    env["key"],
                    entry.previous_wrapped,
                    connector_id=env["cid"],
                    device_id=entry.device_id,
                    version=entry.version,
                    slot="previous",
                )
            )
        out[entry.device_id] = [k for k in keys if k is not None]
    return out


class TestDeviceKeyDistribution:
    async def test_flag_off_is_uniform_401(self, env) -> None:  # noqa: ANN001
        response = await env["client"].post("/api/connectors/device-keys", json=_keys_request(env))
        assert response.status_code == 401

    async def test_keys_are_sealed_per_connector_and_signed(self, env, session_factory) -> None:  # noqa: ANN001
        await _enable(session_factory, env["client"]._app, "feature.connector_device_keys")  # type: ignore[attr-defined]
        device_id, dev_key = await _bound_device(env, session_factory)
        response = await env["client"].post("/api/connectors/device-keys", json=_keys_request(env))
        assert response.status_code == 200, response.text
        assert dev_key.hex() not in response.text
        reply = proto.DeviceKeysReply.model_validate(response.json())
        assert (
            proto.verify_response(
                env["key"], reply, expected_connector_id=env["cid"], request_ts=reply.request_ts
            )
            is None
        )
        assert _open(env, reply) == {device_id: [dev_key]}
        # Another connector's key cannot open it.
        entry = reply.keys[0]
        assert (
            proto.unwrap_device_key(
                b"\x05" * 32,
                entry.wrapped,
                connector_id=env["cid"],
                device_id=device_id,
                version=entry.version,
            )
            is None
        )
        # Bound to the device and version.
        assert (
            proto.unwrap_device_key(
                env["key"],
                entry.wrapped,
                connector_id=env["cid"],
                device_id="dev_other",
                version=entry.version,
            )
            is None
        )
        async with session_factory() as session:
            rows = (
                await session.execute(
                    sa.text("SELECT action, metadata FROM audit_logs WHERE action = :a"),
                    {"a": "connector.device_keys_distributed"},
                )
            ).all()
        assert rows and dev_key.hex() not in str(rows)

    async def test_auth_failures_and_replay(self, env, session_factory) -> None:  # noqa: ANN001
        await _enable(session_factory, env["client"]._app, "feature.connector_device_keys")  # type: ignore[attr-defined]
        url = "/api/connectors/device-keys"
        client = env["client"]
        assert (
            await client.post(url, json=_keys_request(env, key=b"\x02" * 32))
        ).status_code == 401
        assert (
            await client.post(url, json=_keys_request(env, ts=protocol.epoch() - 3600))
        ).status_code == 401
        body = _keys_request(env)
        assert (await client.post(url, json=body)).status_code == 200
        assert (await client.post(url, json=body)).status_code == 401
        unknown = dict(_keys_request(env), connector_id="con_nope")
        assert (await client.post(url, json=unknown)).status_code == 401

    async def test_only_own_devices_and_keyset_pagination(
        self, env, session_factory, monkeypatch
    ) -> None:  # noqa: ANN001
        await _enable(session_factory, env["client"]._app, "feature.connector_device_keys")  # type: ignore[attr-defined]
        monkeypatch.setattr(proto, "MAX_KEYS_PAGE", 2)
        ids = [(await _bound_device(env, session_factory))[0] for _ in range(3)]
        async with session_factory() as session:
            unbound = Device(
                org_id=env["org"],
                name="x",
                transport="MQTT",
                address="a",
                signing_key_encrypted=encrypt_secret("aa" * 32),
            )
            session.add(unbound)
            await session.commit()
        seen: list[str] = []
        after = ""
        for i in range(5):
            response = await env["client"].post(
                "/api/connectors/device-keys",
                json=_keys_request(env, after=after, ts=protocol.epoch() + i),
            )
            assert response.status_code == 200, response.text
            reply = proto.DeviceKeysReply.model_validate(response.json())
            seen += [e.device_id for e in reply.keys]
            if reply.next_cursor is None:
                break
            after = reply.next_cursor
        assert seen == sorted(ids)

    async def test_rotation_overlaps_and_is_audited(self, env, session_factory) -> None:  # noqa: ANN001
        app = env["client"]._app  # type: ignore[attr-defined]
        await _enable(session_factory, app, "feature.connector_device_keys")
        device_id, old_key = await _bound_device(env, session_factory)
        url = f"/api/connectors/{env['cid']}/devices/{device_id}/rotate-key"
        rotated = await env["client"].post(url, headers=env["headers"])
        assert rotated.status_code == 200, rotated.text
        new_key = bytes.fromhex(rotated.json()["signingKey"])
        assert new_key != old_key and rotated.json()["keyVersion"] == 2
        reply = proto.DeviceKeysReply.model_validate(
            (
                await env["client"].post("/api/connectors/device-keys", json=_keys_request(env))
            ).json()
        )
        assert _open(env, reply) == {device_id: [new_key, old_key]}
        # A report signed with the old key still verifies during the overlap, and so does
        # one signed with the new key.
        for key in (old_key, new_key):
            report = protocol.build_state_report(key, device_id=device_id, relay_on=True)
            await env["service"].handle_message(
                topics.topic(env["org"], device_id, topics.HEARTBEAT),
                report.model_dump_json().encode(),
            )
            async with session_factory() as session:
                device = await session.get(Device, device_id)
                assert device is not None and device.last_report_sig == report.signature
        # After the overlap the old key is no longer accepted and not distributed.
        async with session_factory() as session:
            device = await session.get(Device, device_id)
            assert device is not None
            device.previous_key_expires_at = datetime.now(UTC) - timedelta(minutes=1)
            await session.commit()
        stale = protocol.build_state_report(old_key, device_id=device_id, relay_on=False)
        await env["service"].handle_message(
            topics.topic(env["org"], device_id, topics.HEARTBEAT), stale.model_dump_json().encode()
        )
        async with session_factory() as session:
            device = await session.get(Device, device_id)
            assert device is not None and device.last_report_sig != stale.signature
        reply = proto.DeviceKeysReply.model_validate(
            (
                await env["client"].post(
                    "/api/connectors/device-keys",
                    json=_keys_request(env, ts=protocol.epoch() + 2),
                )
            ).json()
        )
        assert _open(env, reply) == {device_id: [new_key]}
        async with session_factory() as session:
            actions = (
                (await session.execute(sa.text("SELECT action FROM audit_logs"))).scalars().all()
            )
        assert "connector.device_key_rotated" in actions

    async def test_rotation_is_admin_org_scoped_and_flagged(
        self, env, session_factory, seeded, auth
    ) -> None:  # noqa: ANN001
        device_id, _ = await _bound_device(env, session_factory)
        url = f"/api/connectors/{env['cid']}/devices/{device_id}/rotate-key"
        # Flag off.
        assert (await env["client"].post(url, headers=env["headers"])).status_code == 404
        await _enable(session_factory, env["client"]._app, "feature.connector_device_keys")  # type: ignore[attr-defined]
        assert (await env["client"].post(url)).status_code in (401, 403)
        other = f"/api/connectors/{env['cid']}/devices/dev_missing/rotate-key"
        assert (await env["client"].post(other, headers=env["headers"])).status_code == 404


def _clip_headers(env: dict, source_id: str, body: bytes, **kw) -> dict[str, str]:  # noqa: ANN003
    ts = kw.get("ts", protocol.epoch())
    digest = hashlib.sha256(body).hexdigest()
    return {
        proto.FRAME_HEADER_CONNECTOR: env["cid"],
        proto.FRAME_HEADER_TS: str(ts),
        proto.FRAME_HEADER_SIGNATURE: proto.clip_signature_for_digest(
            kw.get("key", env["key"]),
            connector_id=env["cid"],
            source_id=source_id,
            ts=ts,
            sha256=digest,
            event_id=kw.get("event_id"),
        ),
        proto.FRAME_HEADER_SHA256: digest,
        **({proto.CLIP_HEADER_EVENT: kw["event_id"]} if kw.get("event_id") else {}),
    }


MP4 = b"\x00\x00\x00\x18ftypmp42" + b"0" * 100


class TestClipUpload:
    async def test_signed_clip_is_stored_and_audited(self, env, session_factory) -> None:  # noqa: ANN001
        await _enable(session_factory, env["client"]._app, "feature.connector_clips")  # type: ignore[attr-defined]
        source_id = await _frame_source(env, session_factory)
        response = await env["client"].post(
            f"/api/connectors/clips/{source_id}",
            content=MP4,
            headers=_clip_headers(env, source_id, MP4),
        )
        assert response.status_code == 202, response.text
        key = response.json()["key"]
        assert key.startswith(f"{env['org']}/{source_id}/connector-clips/")
        assert env["storage"].puts[key] == MP4
        async with session_factory() as session:
            actions = (
                (await session.execute(sa.text("SELECT action FROM audit_logs"))).scalars().all()
            )
        assert "connector.clip_uploaded" in actions

    async def test_flag_off_and_auth_failures(self, env, session_factory, monkeypatch) -> None:  # noqa: ANN001
        from app.routers import connectors as router

        reads: list[int] = []
        original = router._read_capped

        async def spy(request, limit):  # noqa: ANN001, ANN202
            reads.append(limit)
            return await original(request, limit)

        monkeypatch.setattr(router, "_read_capped", spy)
        source_id = await _frame_source(env, session_factory)
        url = f"/api/connectors/clips/{source_id}"
        client = env["client"]
        good = _clip_headers(env, source_id, MP4)
        assert (await client.post(url, content=MP4, headers=good)).status_code == 401  # flag off
        await _enable(session_factory, client._app, "feature.connector_clips")  # type: ignore[attr-defined]
        bad_key = _clip_headers(env, source_id, MP4, key=b"\x02" * 32)
        assert (await client.post(url, content=MP4, headers=bad_key)).status_code == 401
        stale = _clip_headers(env, source_id, MP4, ts=protocol.epoch() - 3600)
        assert (await client.post(url, content=MP4, headers=stale)).status_code == 401
        # A frame signature is not a clip signature.
        frame_sig = _frame_headers(env, source_id, MP4)
        frame_sig.pop(proto.FRAME_HEADER_MOTION)
        assert (await client.post(url, content=MP4, headers=frame_sig)).status_code == 401
        assert reads == []
        # Digest does not match the body: read, then refused.
        other = MP4 + b"1"
        assert (
            await client.post(url, content=other, headers=_clip_headers(env, source_id, MP4))
        ).status_code == 401
        # Replay of an accepted clip.
        assert (await client.post(url, content=MP4, headers=good)).status_code == 202
        assert (await client.post(url, content=MP4, headers=good)).status_code == 401
        assert len(env["storage"].puts) == 1

    async def test_size_cap_and_other_connectors_camera(
        self, env, session_factory, seeded, monkeypatch
    ) -> None:  # noqa: ANN001
        await _enable(session_factory, env["client"]._app, "feature.connector_clips")  # type: ignore[attr-defined]
        monkeypatch.setattr(proto, "MAX_CLIP_BYTES", 500)
        source_id = await _frame_source(env, session_factory)
        url = f"/api/connectors/clips/{source_id}"
        huge = MP4 + b"0" * 1000
        response = await env["client"].post(
            url, content=huge, headers=_clip_headers(env, source_id, huge)
        )
        assert response.status_code == 413
        # Not an MP4.
        junk = b"x" * 50
        response = await env["client"].post(
            url, content=junk, headers=_clip_headers(env, source_id, junk)
        )
        assert response.status_code == 415
        # A camera of another org is a uniform 401.
        foreign = f"/api/connectors/clips/{seeded['source_id']}"
        response = await env["client"].post(
            foreign, content=MP4, headers=_clip_headers(env, seeded["source_id"], MP4)
        )
        assert response.status_code == 401
        assert env["storage"].puts == {}


class TestClipEventLinkage:
    """Clips carry an event id (signed), are reaped, exported and deleted with the tenant."""

    async def _upload(self, env, source_id: str, body: bytes = MP4, **kw):  # noqa: ANN001, ANN003, ANN202
        return await env["client"].post(
            f"/api/connectors/clips/{source_id}",
            content=body,
            headers=_clip_headers(env, source_id, body, **kw),
        )

    async def test_event_link_is_signed_and_scoped(self, env, session_factory, seeded) -> None:  # noqa: ANN001
        from test_public_api_compliance import make_event

        await _enable(session_factory, env["client"]._app, "feature.connector_clips")  # type: ignore[attr-defined]
        source_id = await _frame_source(env, session_factory)
        event_id = await make_event(session_factory, {**seeded, "source_id": source_id})
        foreign_event = await make_event(
            session_factory, {**seeded, "source_id": seeded["source_id"]}, age_days=1
        )
        ok = await self._upload(env, source_id, event_id=event_id)
        assert ok.status_code == 202, ok.text
        async with session_factory() as session:
            clip = (await session.execute(sa.select(ConnectorClip))).scalar_one()
        assert clip.event_id == event_id and clip.org_id == env["org"]
        assert clip.expires_at is not None and clip.size_bytes == len(MP4)

        # The event id is part of the signature: adding one to a signed upload is refused.
        body = MP4 + b"1"
        headers = _clip_headers(env, source_id, body)
        headers[proto.CLIP_HEADER_EVENT] = event_id
        assert (
            await env["client"].post(
                f"/api/connectors/clips/{source_id}", content=body, headers=headers
            )
        ).status_code == 401
        # An event of another camera is refused even when correctly signed.
        body2 = MP4 + b"2"
        assert (
            await self._upload(env, source_id, body2, event_id=foreign_event)
        ).status_code == 404
        # Without an event id the clip is stored unlinked.
        body3 = MP4 + b"3"
        assert (await self._upload(env, source_id, body3)).status_code == 202

    async def test_reaper_export_and_deletion_cover_clips(
        self, env, session_factory, seeded
    ) -> None:  # noqa: ANN001
        import zipfile
        from datetime import UTC, datetime, timedelta
        from io import BytesIO

        from test_public_api_compliance import FakeStorage as ComplianceStorage
        from test_public_api_compliance import make_event, make_sweeps

        from app.models import DataExport, DeletionRequest
        from app.services import compliance

        await _enable(session_factory, env["client"]._app, "feature.connector_clips")  # type: ignore[attr-defined]
        source_id = await _frame_source(env, session_factory)
        event_id = await make_event(session_factory, {**seeded, "source_id": source_id})
        resp = await self._upload(env, source_id, event_id=event_id)
        key = resp.json()["key"]
        storage = ComplianceStorage()
        storage.objects[key] = MP4

        # Export lists clip metadata with the event link and includes the object.
        async with session_factory() as session:
            export = await compliance.create_export(session, env["org"], None)
            await session.commit()
            export_id = export.id
        await compliance.run_export(export_id, storage)
        async with session_factory() as session:
            row = await session.get(DataExport, export_id)
        assert row is not None and row.status == "ready", row and row.error
        assert row.counts["clips"] == 1
        with zipfile.ZipFile(BytesIO(storage.objects[row.storage_key])) as archive:
            manifest = json.loads(archive.read("clips_manifest.json"))
            assert manifest[0]["event_id"] == event_id and manifest[0]["included"] is True
            assert archive.read(manifest[0]["path"]) == MP4
            assert "storage_key" in manifest[0]

        # Not yet due: the reaper keeps it. Once due it deletes object then row.
        await make_sweeps(storage).reap_expired_media()
        assert key in storage.objects
        async with session_factory() as session:
            await session.execute(
                sa.update(ConnectorClip).values(expires_at=datetime.now(UTC) - timedelta(hours=1))
            )
            await session.commit()
        await make_sweeps(storage).reap_expired_media()
        assert key not in storage.objects
        async with session_factory() as session:
            assert (await session.execute(sa.select(ConnectorClip))).first() is None

        # Tenant deletion removes clip objects too.
        body = MP4 + b"9"
        resp2 = await self._upload(env, source_id, body, event_id=event_id)
        key2 = resp2.json()["key"]
        storage.objects[key2] = body
        async with session_factory() as session:
            owner_id = (
                await session.execute(
                    sa.text("SELECT id FROM users WHERE email = :e"), {"e": seeded["owner_email"]}
                )
            ).scalar_one()
            await compliance.request_deletion(session, env["org"], owner_id)
            await session.commit()
        later = datetime.now(UTC) + timedelta(days=15)
        assert await compliance.process_deletions(storage, now=later) == 1
        assert key2 not in storage.objects
        async with session_factory() as session:
            assert (await session.execute(sa.select(ConnectorClip))).first() is None
            request = (await session.execute(sa.select(DeletionRequest))).scalar_one()
        assert request.receipt["rowsDeleted"]["connector_clips"] == 1

    async def test_legal_hold_freezes_clips(self, env, session_factory, seeded) -> None:  # noqa: ANN001
        from datetime import UTC, datetime, timedelta

        from test_public_api_compliance import FakeStorage as ComplianceStorage
        from test_public_api_compliance import make_sweeps

        from app.models import LegalHold

        await _enable(session_factory, env["client"]._app, "feature.connector_clips")  # type: ignore[attr-defined]
        source_id = await _frame_source(env, session_factory)
        key = (await self._upload(env, source_id)).json()["key"]
        storage = ComplianceStorage()
        storage.objects[key] = MP4
        async with session_factory() as session:
            await session.execute(
                sa.update(ConnectorClip).values(expires_at=datetime.now(UTC) - timedelta(hours=1))
            )
            session.add(LegalHold(org_id=env["org"], reason="investigation"))
            await session.commit()
        await make_sweeps(storage).reap_expired_media()
        assert key in storage.objects
