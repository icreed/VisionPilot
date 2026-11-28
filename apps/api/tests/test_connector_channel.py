"""Connector command channel, state upload and frame upload. SQLite, fakes for Redis and S3."""

from __future__ import annotations

import asyncio
import hashlib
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

from app.models import CameraSource, Connector, ConnectorCommand, Device, Trigger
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
