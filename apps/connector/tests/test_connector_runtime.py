"""Command channel, offline queues, edge inference, masks and the real gateway clients.

Everything runs against fakes: a mock HTTP transport, a fake aiomqtt module and a fake bleak
module. Nothing here touches a broker, a BLE adapter, ffmpeg or a camera.
"""

from __future__ import annotations

import asyncio
import json
import stat
from collections.abc import AsyncIterator
from types import SimpleNamespace

import httpx
import numpy as np
import pytest
from visionpilot_core import connector as proto
from visionpilot_core.devices import protocol, topics

from visionpilot_connector import ble as ble_module
from visionpilot_connector.agent import Agent
from visionpilot_connector.ble import BleakGateway, parse_report
from visionpilot_connector.cloud import CloudClient, CloudError, CloudRejected
from visionpilot_connector.commands import CommandForwarder
from visionpilot_connector.config import Credential
from visionpilot_connector.edge import (
    EdgeSelector,
    EdgeStats,
    HogPersonDetector,
    MotionGate,
    decode_jpeg,
)
from visionpilot_connector.frame_queue import FrameQueue
from visionpilot_connector.gateways import BleBridge, LocalMessage, LocalMqttBridge
from visionpilot_connector.masks import MaskConfigError, PolygonMask, load_masks
from visionpilot_connector.mqtt_client import AiomqttGateway, BrokerUnavailable
from visionpilot_connector.relay import RtspRelay
from visionpilot_connector.runtime import Runtime
from visionpilot_connector.state_queue import StateQueue
from visionpilot_connector.uploader import QueuedUploader

KEY_HEX = "33" * 32
KEY = bytes.fromhex(KEY_HEX)
DEV_KEY = bytes.fromhex("11" * 32)
CRED = Credential(connector_id="con_1", signing_key=KEY_HEX, org_id="org_1")
ORG = "org_1"
DEVICE = "dev_abc"


def jpeg(image: np.ndarray) -> bytes:
    import cv2

    ok, buf = cv2.imencode(".jpg", image)
    assert ok
    return bytes(buf.tobytes())


def grey(value: int, size: int = 96) -> np.ndarray:
    return np.full((size, size, 3), value, dtype=np.uint8)


def http(handler) -> httpx.AsyncClient:  # noqa: ANN001
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# ------------------------------------------------------------------ cloud client


class TestCloudChannel:
    async def test_poll_is_signed_and_reply_verified(self) -> None:
        seen: list[proto.CommandPoll] = []
        command = proto.RelayedCommand(command_id="c1", device_id=DEVICE, payload="{}")

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/api/connectors/commands/poll"
            poll = proto.CommandPoll.model_validate_json(request.content)
            seen.append(poll)
            assert proto.verify_request(KEY, poll, expected_connector_id="con_1") is None
            reply = proto.CommandPollReply(
                connector_id="con_1", request_ts=poll.ts, ts=poll.ts, commands=[command]
            )
            return httpx.Response(200, json=proto.sign_request(KEY, reply).model_dump(mode="json"))

        cloud = CloudClient("https://api", CRED, client=http(handler))
        assert await cloud.poll_commands() == [command]
        await cloud.poll_commands()
        # Timestamps strictly increase even inside one second.
        assert seen[1].ts > seen[0].ts

    async def test_poll_reply_signed_with_another_key_is_rejected(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            poll = proto.CommandPoll.model_validate_json(request.content)
            reply = proto.CommandPollReply(
                connector_id="con_1",
                request_ts=poll.ts,
                ts=poll.ts,
                commands=[proto.RelayedCommand(command_id="c", device_id="d", payload="{}")],
            )
            return httpx.Response(
                200, json=proto.sign_request(b"\x09" * 32, reply).model_dump(mode="json")
            )

        cloud = CloudClient("https://api", CRED, client=http(handler))
        with pytest.raises(CloudError):
            await cloud.poll_commands()

    async def test_state_upload_sends_topics_and_checks_receipt(self) -> None:
        queue = StateQueue()
        queue.put(topics.topic(ORG, DEVICE, topics.STATE), b'{"a":1}', received_at=5)
        queue.put(topics.topic(ORG, DEVICE, topics.STATE), b"\xff\xfe", received_at=6)
        bodies: list[proto.StateBatch] = []

        def handler(request: httpx.Request) -> httpx.Response:
            batch = proto.StateBatch.model_validate_json(request.content)
            bodies.append(batch)
            receipt = proto.StateReceipt(
                connector_id="con_1", request_ts=batch.ts, ts=batch.ts, accepted=len(batch.items)
            )
            return httpx.Response(
                200, json=proto.sign_request(KEY, receipt).model_dump(mode="json")
            )

        cloud = CloudClient("https://api", CRED, client=http(handler))
        assert await queue.flush(cloud.upload_state) == 2
        assert len(queue) == 0
        # The undecodable payload is not sent as text.
        assert [i.payload for i in bodies[0].items] == ['{"a":1}']

    async def test_frame_upload_signs_headers_and_body(self) -> None:
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["headers"] = dict(request.headers)
            captured["body"] = request.content
            captured["path"] = request.url.path
            return httpx.Response(202, json={"accepted": True})

        cloud = CloudClient("https://api", CRED, client=http(handler))
        await cloud.upload_frame("src_1", b"\xff\xd8data", 0.0, 0.25)
        h = captured["headers"]
        assert captured["path"] == "/api/connectors/frames/src_1"
        assert (
            proto.verify_frame(
                KEY,
                connector_id=h[proto.FRAME_HEADER_CONNECTOR],
                source_id="src_1",
                ts=int(h[proto.FRAME_HEADER_TS]),
                signature=h[proto.FRAME_HEADER_SIGNATURE],
                body=captured["body"],
                motion=0.25,
            )
            is None
        )

    @pytest.mark.parametrize(
        ("status", "exc"), [(503, CloudError), (429, CloudError), (415, CloudRejected)]
    )
    async def test_frame_status_classification(self, status: int, exc: type[Exception]) -> None:
        cloud = CloudClient("https://api", CRED, client=http(lambda r: httpx.Response(status)))
        with pytest.raises(exc) as info:
            await cloud.upload_frame("s", b"x", 0.0)
        assert isinstance(info.value, CloudRejected) is (exc is CloudRejected)


# ------------------------------------------------------------------ persistent queues


class TestPersistence:
    def test_state_queue_survives_a_restart_and_file_is_private(self, tmp_path) -> None:  # noqa: ANN001
        path = tmp_path / "state.db"
        first = StateQueue(path=path)
        first.put(topics.topic(ORG, DEVICE, topics.STATE), b"{}", received_at=1)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        reopened = StateQueue(path=path)
        assert len(reopened) == 1

    async def test_flush_keeps_a_failed_batch_and_orders_items(self, tmp_path) -> None:  # noqa: ANN001
        queue = StateQueue(path=tmp_path / "q.db")
        for i in range(5):
            queue.put(topics.topic(ORG, DEVICE, topics.STATE), str(i).encode(), received_at=i)
        calls = 0

        async def flaky(items) -> None:  # noqa: ANN001
            nonlocal calls
            calls += 1
            if calls == 2:
                raise CloudError("down")

        assert await queue.flush(flaky, batch=2) == 2
        assert len(queue) == 3
        seen: list[bytes] = []

        async def record(items) -> None:  # noqa: ANN001
            seen.extend(i.payload for i in items)

        await queue.flush(record, batch=10)
        assert seen == [b"2", b"3", b"4"]

    def test_overflow_drops_oldest(self) -> None:
        queue = StateQueue(max_items=3)
        for i in range(5):
            queue.put(topics.topic(ORG, DEVICE, topics.STATE), str(i).encode(), received_at=i)
        assert len(queue) == 3 and queue.dropped == 2

    async def test_frame_queue_is_bounded_by_bytes_and_persists(self, tmp_path) -> None:  # noqa: ANN001
        path = tmp_path / "f.db"
        queue = FrameQueue(max_items=10, max_bytes=250, path=path)
        for _ in range(4):
            assert queue.put("s", b"x" * 100, 0.1)
        assert len(queue) == 2 and queue.dropped == 2
        assert not queue.put("s", b"y" * 300, 0.1)
        assert len(FrameQueue(path=path)) == 2

    async def test_uploader_queues_during_outage_and_drains_in_order(self, tmp_path) -> None:  # noqa: ANN001
        sent: list[bytes] = []
        down = True

        class Cloud:
            async def upload_frame(self, source_id, jpeg, captured_at, motion=0.0) -> None:  # noqa: ANN001
                if down:
                    raise CloudError("down")
                sent.append(jpeg)

            async def upload_clip(self, source_id, frames, captured_at) -> None:  # noqa: ANN001
                raise CloudRejected("no clips")

        uploader = QueuedUploader(Cloud(), FrameQueue(path=tmp_path / "f.db"))
        await uploader.upload_frame("s", b"1", 0.0)
        await uploader.upload_frame("s", b"2", 0.0)
        assert uploader.queued == 2 and sent == []
        down = False
        # A new frame goes behind the queued ones so order is kept.
        await uploader.upload_frame("s", b"3", 0.0)
        assert sent == []
        assert await uploader.drain() == 3
        assert sent == [b"1", b"2", b"3"]
        await uploader.upload_frame("s", b"4", 0.0)
        assert sent[-1] == b"4"

    async def test_refused_frame_is_dropped_not_retried(self, tmp_path) -> None:  # noqa: ANN001
        class Cloud:
            async def upload_frame(self, *a, **k) -> None:  # noqa: ANN002, ANN003
                raise CloudRejected("415")

            async def upload_clip(self, *a, **k) -> None:  # noqa: ANN002, ANN003
                raise CloudRejected("415")

        queue = FrameQueue(path=tmp_path / "f.db")
        uploader = QueuedUploader(Cloud(), queue)
        await uploader.upload_frame("s", b"1", 0.0)
        assert len(queue) == 0 and uploader.rejected == 1


# ------------------------------------------------------------------ runtime


class FakeCloud:
    def __init__(self, commands: list[proto.RelayedCommand] | None = None) -> None:
        self.commands = commands or []
        self.fail = False
        self.states: list[int] = []

    async def heartbeat(self, **kw):  # noqa: ANN003, ANN201
        raise AssertionError("not used")

    async def poll_commands(self) -> list[proto.RelayedCommand]:
        if self.fail:
            raise CloudError("down")
        out, self.commands = self.commands, []
        return out

    async def upload_state(self, items) -> None:  # noqa: ANN001
        if self.fail:
            raise CloudError("down")
        self.states.append(len(items))

    async def upload_frame(self, *a, **k) -> None:  # noqa: ANN002, ANN003
        return None


class FakeMqtt:
    def __init__(self) -> None:
        self.inbound: list[LocalMessage] = []
        self.published: list[tuple[str, bytes]] = []
        self.up = True

    async def poll(self) -> list[LocalMessage]:
        out, self.inbound = self.inbound, []
        return out

    async def publish(self, topic: str, payload: bytes) -> None:
        if not self.up:
            raise BrokerUnavailable("down")
        self.published.append((topic, payload))


def _runtime(cloud: FakeCloud, mqtt: FakeMqtt, queue: StateQueue) -> Runtime:
    class Sink:
        target: LocalMqttBridge

        async def deliver(self, device_id: str, payload: bytes) -> None:
            await self.target.deliver(device_id, payload)

    sink = Sink()
    forwarder = CommandForwarder({DEVICE: DEV_KEY}, sink)
    bridge = LocalMqttBridge(mqtt, queue, forwarder, ORG)
    sink.target = bridge
    agent = Agent(cloud, queue, ["mqtt_gateway"])  # type: ignore[arg-type]
    return Runtime(cloud=cloud, agent=agent, queue=queue, forwarder=forwarder, mqtt=bridge)  # type: ignore[arg-type]


def _signed_command(**kw) -> proto.RelayedCommand:  # noqa: ANN003
    env = protocol.build_command(
        kw.get("key", DEV_KEY),
        device_id=DEVICE,
        command_id=kw.get("command_id", "command-0001"),
        state=True,
        duration_s=5,
        ttl_seconds=30,
    )
    return proto.RelayedCommand(
        command_id=env.command_id,
        device_id=DEVICE,
        payload=protocol.canonical_json(env.model_dump(mode="json")).decode(),
    )


class TestRuntime:
    async def test_verified_command_is_published_to_the_local_device_topic(self) -> None:
        mqtt = FakeMqtt()
        runtime = _runtime(FakeCloud([_signed_command()]), mqtt, StateQueue())
        assert await runtime.poll_commands_once() == 1
        assert mqtt.published[0][0] == topics.cmd_topic(ORG, DEVICE)

    async def test_command_with_wrong_device_key_is_dropped(self) -> None:
        mqtt = FakeMqtt()
        runtime = _runtime(FakeCloud([_signed_command(key=b"\x07" * 32)]), mqtt, StateQueue())
        assert await runtime.poll_commands_once() == 0
        assert mqtt.published == [] and runtime.dropped_commands == 1

    async def test_command_is_lost_not_queued_when_local_broker_is_down(self) -> None:
        mqtt = FakeMqtt()
        mqtt.up = False
        queue = StateQueue()
        runtime = _runtime(FakeCloud([_signed_command()]), mqtt, queue)
        assert await runtime.poll_commands_once() == 0
        assert runtime.dropped_commands == 1 and len(queue) == 0
        mqtt.up = True
        assert await runtime.poll_commands_once() == 0
        assert mqtt.published == []

    async def test_poll_failure_does_not_raise(self) -> None:
        cloud = FakeCloud()
        cloud.fail = True
        runtime = _runtime(cloud, FakeMqtt(), StateQueue())
        assert await runtime.poll_commands_once() == 0

    async def test_local_state_queues_offline_and_flushes_when_online(self) -> None:
        cloud = FakeCloud()
        mqtt = FakeMqtt()
        queue = StateQueue()
        runtime = _runtime(cloud, mqtt, queue)
        mqtt.inbound = [LocalMessage(topics.topic(ORG, DEVICE, topics.STATE), b'{"x":1}')]
        runtime.agent.online = False
        await runtime.local_once()
        assert len(queue) == 1 and cloud.states == []
        runtime.agent.online = True
        assert await runtime.local_once() == 1
        assert cloud.states == [1] and len(queue) == 0

    async def test_run_stops_cleanly(self) -> None:
        runtime = _runtime(FakeCloud(), FakeMqtt(), StateQueue())

        class QuickCloud(FakeCloud):
            async def heartbeat(self, **kw):  # noqa: ANN003, ANN201
                raise CloudError("down")

        runtime.agent._cloud = QuickCloud()  # type: ignore[assignment]
        stop = asyncio.Event()
        task = asyncio.create_task(runtime.run(stop))
        await asyncio.sleep(0.05)
        stop.set()
        await asyncio.wait_for(task, timeout=3)

    async def test_relays_follow_the_assignment(self) -> None:
        started: list[str] = []

        class Runner:
            async def frames(self, url: str, fps: float) -> AsyncIterator[bytes]:
                started.append(url)
                await asyncio.sleep(10)
                yield b""

        class Up:
            async def upload_frame(self, *a, **k) -> None:  # noqa: ANN002, ANN003
                return None

            async def upload_clip(self, *a, **k) -> None:  # noqa: ANN002, ANN003
                return None

        runtime = _runtime(FakeCloud(), FakeMqtt(), StateQueue())
        runtime.relay = RtspRelay(Runner(), Up())  # type: ignore[arg-type]
        runtime.agent.sources = [
            proto.AssignedSource(source_id="s1", url="rtsp://a", sample_fps=1, burst_fps=2)
        ]
        runtime.sync_relays()
        await asyncio.sleep(0.05)
        assert started == ["rtsp://a"]
        runtime.agent.sources = []
        runtime.sync_relays()
        await asyncio.sleep(0.01)
        assert runtime._relays == {}


# ------------------------------------------------------------------ gateways


class FakeAiomqttClient:
    instances: list[FakeAiomqttClient] = []

    def __init__(self, **kw) -> None:  # noqa: ANN003
        self.kw = kw
        self.subscribed: list[str] = []
        self.published: list[tuple[str, bytes]] = []
        self.queue: asyncio.Queue = asyncio.Queue()
        FakeAiomqttClient.instances.append(self)

    async def __aenter__(self) -> FakeAiomqttClient:
        return self

    async def __aexit__(self, *a) -> None:  # noqa: ANN002
        return None

    async def subscribe(self, pattern: str, qos: int = 0) -> None:
        self.subscribed.append(pattern)

    async def publish(self, topic: str, payload: bytes, qos: int = 0) -> None:
        self.published.append((topic, payload))

    @property
    def messages(self):  # noqa: ANN201
        async def gen():  # noqa: ANN202
            while True:
                yield await self.queue.get()

        return gen()


class TestAiomqttGateway:
    async def test_subscribes_to_own_org_only_buffers_and_publishes(self) -> None:
        FakeAiomqttClient.instances.clear()
        module = SimpleNamespace(Client=FakeAiomqttClient, TLSParameters=lambda **k: k)
        gateway = AiomqttGateway("mqtt://127.0.0.1:1883", ORG, module=module)  # type: ignore[arg-type]
        with pytest.raises(BrokerUnavailable):
            await gateway.publish("t", b"x")
        await gateway.start()
        await asyncio.sleep(0.05)
        client = FakeAiomqttClient.instances[0]
        assert client.subscribed and all(p.startswith(f"vp/{ORG}/+/") for p in client.subscribed)
        assert client.kw["hostname"] == "127.0.0.1" and client.kw["port"] == 1883
        await client.queue.put(SimpleNamespace(topic="vp/org_1/dev/state", payload=b"{}"))
        await asyncio.sleep(0.05)
        assert [m.topic for m in await gateway.poll()] == ["vp/org_1/dev/state"]
        assert await gateway.poll() == []
        await gateway.publish("vp/org_1/dev/cmd", b"c")
        assert client.published == [("vp/org_1/dev/cmd", b"c")]
        await gateway.stop()

    async def test_reconnects_after_a_dropped_connection(self) -> None:
        FakeAiomqttClient.instances.clear()

        class Flaky(FakeAiomqttClient):
            async def subscribe(self, pattern: str, qos: int = 0) -> None:
                if len(FakeAiomqttClient.instances) == 1:
                    raise ConnectionError("lost")
                await super().subscribe(pattern, qos)

        module = SimpleNamespace(Client=Flaky, TLSParameters=lambda **k: k)
        gateway = AiomqttGateway(
            "mqtt://h",
            ORG,
            module=module,
            reconnect_seconds=0.01,  # type: ignore[arg-type]
        )
        await gateway.start()
        await asyncio.sleep(0.2)
        assert len(FakeAiomqttClient.instances) >= 2
        await gateway.stop()

    def test_bad_url_is_refused(self) -> None:
        with pytest.raises(ValueError):
            AiomqttGateway("http://x", ORG)


class FakeBleakClient:
    log: list[tuple[str, bytes]] = []
    status = b"ok"
    report = b""
    fail = False

    def __init__(self, address: str, timeout: float = 0) -> None:
        self.address = address

    async def __aenter__(self) -> FakeBleakClient:
        if FakeBleakClient.fail:
            raise OSError("no adapter")
        return self

    async def __aexit__(self, *a) -> None:  # noqa: ANN002
        return None

    async def write_gatt_char(self, char: str, data: bytes, response: bool = False) -> None:
        FakeBleakClient.log.append((char, bytes(data)))

    async def read_gatt_char(self, char: str) -> bytes:
        return FakeBleakClient.status if char == ble_module.STATUS_CHAR else FakeBleakClient.report


class FakeScanner:
    @staticmethod
    async def discover(timeout: float, return_adv: bool) -> dict:  # noqa: ASYNC109
        dev = lambda a, n: SimpleNamespace(address=a, name=n)  # noqa: E731
        return {
            "AA": (
                dev("AA", "relay"),
                SimpleNamespace(
                    service_uuids=[ble_module.SERVICE_UUID.upper()], local_name="VP", rssi=-70
                ),
            ),
            "BB": (
                dev("BB", "tv"),
                SimpleNamespace(service_uuids=["1234"], local_name=None, rssi=-40),
            ),
            "CC": (
                dev("CC", None),
                SimpleNamespace(service_uuids=[ble_module.SERVICE_UUID], local_name=None, rssi=-50),
            ),
        }


class TestBleakGateway:
    def _gateway(self) -> BleakGateway:
        FakeBleakClient.log = []
        FakeBleakClient.fail = False
        return BleakGateway(SimpleNamespace(BleakScanner=FakeScanner, BleakClient=FakeBleakClient))  # type: ignore[arg-type]

    async def test_scan_keeps_only_visionpilot_devices_strongest_first(self) -> None:
        adverts = await self._gateway().scan(1.0)
        assert [a.address for a in adverts] == ["CC", "AA"]

    async def test_provision_writes_code_first_then_chunked_payload(self) -> None:
        gateway = self._gateway()
        payload = b"p" * 400
        assert await gateway.provision("AA", "123456", payload) is True
        chars = [c for c, _ in FakeBleakClient.log]
        assert chars[0] == ble_module.SETUP_CODE_CHAR
        assert chars[1:] == [ble_module.PROVISION_CHAR] * 3
        assert (
            b"".join(d for c, d in FakeBleakClient.log if c == ble_module.PROVISION_CHAR) == payload
        )

    async def test_provision_failure_returns_false_without_leaking_secrets(self, caplog) -> None:  # noqa: ANN001
        gateway = self._gateway()
        FakeBleakClient.status = b"bad_code"
        try:
            assert await gateway.provision("AA", "999999", b"wifi-password") is False
            FakeBleakClient.fail = True
            assert await gateway.provision("AA", "999999", b"wifi-password") is False
        finally:
            FakeBleakClient.status = b"ok"
            FakeBleakClient.fail = False
        assert "999999" not in caplog.text and "wifi-password" not in caplog.text

    async def test_read_returns_the_device_signed_report(self) -> None:
        gateway = self._gateway()
        report = protocol.build_state_report(DEV_KEY, device_id=DEVICE, relay_on=True)
        FakeBleakClient.report = report.model_dump_json().encode()
        reading = await gateway.read("AA")
        assert reading is not None and reading.device_id == DEVICE
        queue = StateQueue()
        bridge = BleBridge(gateway, queue, ORG)
        assert await bridge.relay_reading("AA") is True
        assert len(queue) == 1

    def test_parse_report_rejects_junk(self) -> None:
        assert parse_report("AA", b"nope") is None
        assert parse_report("AA", b"[1]") is None
        assert parse_report("AA", b"x" * 5000) is None
        assert parse_report("AA", json.dumps({"device_id": 3}).encode()) is None


# ------------------------------------------------------------------ edge inference and masks


def _scene(box: bool) -> np.ndarray:
    image = grey(40)
    if box:
        image[20:70, 20:70] = 230
    return image


class TestEdgeInference:
    def test_static_scene_is_filtered_and_motion_passes(self) -> None:
        stats = EdgeStats()
        selector = EdgeSelector(MotionGate(threshold=0.05, warmup_frames=2), None, stats)
        decisions = [selector.decide(jpeg(_scene(False))).keep for _ in range(8)]
        assert not any(decisions)
        moved = selector.decide(jpeg(_scene(True)))
        assert moved.keep and moved.motion > 0.05
        assert stats.seen == 9 and stats.person_passed == 1
        assert stats.reduction == pytest.approx(1 - 1 / 9)

    def test_person_stage_can_veto_motion(self) -> None:
        class NoPerson:
            def has_person(self, image) -> bool:  # noqa: ANN001
                return False

        stats = EdgeStats()
        selector = EdgeSelector(MotionGate(threshold=0.05, warmup_frames=1), NoPerson(), stats)
        for _ in range(4):
            selector.decide(jpeg(_scene(False)))
        assert selector.decide(jpeg(_scene(True))).keep is False
        assert stats.motion_passed == 1 and stats.person_passed == 0

    def test_undecodable_frame_is_not_kept(self) -> None:
        selector = EdgeSelector(MotionGate())
        assert selector.decide(b"garbage").keep is False

    @pytest.mark.skipif(
        not hasattr(__import__("cv2"), "HOGDescriptor"), reason="OpenCV build without HOG"
    )
    def test_hog_detector_runs_and_finds_nothing_in_a_flat_image(self) -> None:
        assert HogPersonDetector().has_person(grey(128, 200)) is False

    async def test_relay_uploads_only_frames_the_selector_keeps(self) -> None:
        frames = [jpeg(_scene(False)) for _ in range(6)] + [jpeg(_scene(True))]
        sent: list[tuple[str, float]] = []

        class Runner:
            async def frames(self, url: str, fps: float) -> AsyncIterator[bytes]:
                for f in frames:
                    yield f

        class Up:
            async def upload_frame(self, source_id, jpeg, captured_at, motion=0.0) -> None:  # noqa: ANN001
                sent.append((source_id, motion))

            async def upload_clip(self, *a, **k) -> None:  # noqa: ANN002, ANN003
                return None

        stats = EdgeStats()
        relay = RtspRelay(
            Runner(),  # type: ignore[arg-type]
            Up(),  # type: ignore[arg-type]
            min_interval_s=0.0,
            select_factory=lambda sid: EdgeSelector(
                MotionGate(threshold=0.05, warmup_frames=2), None, stats
            ),
        )
        source = proto.AssignedSource(source_id="s1", url="rtsp://x", sample_fps=1, burst_fps=2)
        result = await relay.run_source(source, clock=lambda: 0.0)
        assert result.seen == 7 and result.uploaded == 1
        assert sent[0][0] == "s1" and sent[0][1] > 0.05


class TestMasks:
    def _masks(self, tmp_path):  # noqa: ANN001, ANN202
        path = tmp_path / "masks.json"
        path.write_text(json.dumps({"s1": [[[0, 0], [0.5, 0], [0.5, 0.5], [0, 0.5]]]}))
        return load_masks(path)

    def test_masked_region_is_black_and_rest_is_kept(self, tmp_path) -> None:  # noqa: ANN001
        mask = PolygonMask(self._masks(tmp_path))
        out = decode_jpeg(mask(jpeg(grey(200, 100)), "s1"))
        assert out[10, 10].max() < 20
        assert out[90, 90].min() > 180

    def test_camera_without_polygons_is_unchanged(self, tmp_path) -> None:  # noqa: ANN001
        mask = PolygonMask(self._masks(tmp_path))
        original = jpeg(grey(200))
        assert mask(original, "other") is original

    def test_bad_config_is_refused(self, tmp_path) -> None:  # noqa: ANN001
        bad = tmp_path / "m.json"
        bad.write_text(json.dumps({"s1": [[[0, 0], [2, 0], [1, 1]]]}))
        with pytest.raises(MaskConfigError):
            load_masks(bad)

    async def test_relay_never_uploads_an_unmasked_frame_when_the_mask_fails(
        self, tmp_path
    ) -> None:  # noqa: ANN001
        mask = PolygonMask(self._masks(tmp_path))
        sent: list[bytes] = []

        class Runner:
            async def frames(self, url: str, fps: float) -> AsyncIterator[bytes]:
                yield b"not a jpeg"
                yield jpeg(grey(200, 100))

        class Up:
            async def upload_frame(self, source_id, jpeg_bytes, captured_at, motion=0.0) -> None:  # noqa: ANN001
                sent.append(jpeg_bytes)

            async def upload_clip(self, *a, **k) -> None:  # noqa: ANN002, ANN003
                return None

        relay = RtspRelay(Runner(), Up(), min_interval_s=0.0, mask=mask)  # type: ignore[arg-type]
        source = proto.AssignedSource(source_id="s1", url="rtsp://x", sample_fps=1, burst_fps=2)
        stats = await relay.run_source(source, clock=lambda: 0.0)
        assert stats.masked_failures == 1 and len(sent) == 1
        assert decode_jpeg(sent[0])[10, 10].max() < 20


# ------------------------------------------------------------------ device keys and clips


class FakeMuxer:
    def __init__(self, out: bytes | Exception) -> None:
        self.out = out

    async def mux(self, frames: list[bytes]) -> bytes:
        if isinstance(self.out, Exception):
            raise self.out
        return self.out


def _keys_handler(pages: dict[str, tuple[list[tuple[str, bytes, bytes | None]], str | None]]):  # noqa: ANN202
    def handler(request: httpx.Request) -> httpx.Response:
        req = proto.DeviceKeysRequest.model_validate_json(request.content)
        assert proto.verify_request(KEY, req, expected_connector_id="con_1") is None
        entries_in, nxt = pages[req.after]
        entries = []
        for device_id, current, previous in entries_in:
            entries.append(
                proto.DeviceKeyEntry(
                    device_id=device_id,
                    version=2,
                    wrapped=proto.wrap_device_key(
                        KEY, current, connector_id="con_1", device_id=device_id, version=2
                    ),
                    previous_wrapped=proto.wrap_device_key(
                        KEY,
                        previous,
                        connector_id="con_1",
                        device_id=device_id,
                        version=2,
                        slot="previous",
                    )
                    if previous
                    else None,
                )
            )
        reply = proto.DeviceKeysReply(
            connector_id="con_1", request_ts=req.ts, ts=req.ts, keys=entries, next_cursor=nxt
        )
        return httpx.Response(200, json=proto.sign_request(KEY, reply).model_dump(mode="json"))

    return handler


class TestDeviceKeys:
    async def test_fetch_follows_pages_and_opens_sealed_keys(self) -> None:
        old = b"\x07" * 32
        pages: dict[str, tuple[list[tuple[str, bytes, bytes | None]], str | None]] = {
            "": ([("dev_a", DEV_KEY, old)], "dev_a"),
            "dev_a": ([("dev_b", old, None)], None),
        }
        cloud = CloudClient("https://api", CRED, client=http(_keys_handler(pages)))
        assert await cloud.fetch_device_keys() == {"dev_a": [DEV_KEY, old], "dev_b": [old]}

    async def test_reply_signed_with_another_key_is_rejected(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            req = proto.DeviceKeysRequest.model_validate_json(request.content)
            reply = proto.DeviceKeysReply(connector_id="con_1", request_ts=req.ts, ts=req.ts)
            return httpx.Response(
                200, json=proto.sign_request(b"\x09" * 32, reply).model_dump(mode="json")
            )

        cloud = CloudClient("https://api", CRED, client=http(handler))
        with pytest.raises(CloudError):
            await cloud.fetch_device_keys()

    async def test_key_sealed_for_another_connector_is_skipped(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            req = proto.DeviceKeysRequest.model_validate_json(request.content)
            entry = proto.DeviceKeyEntry(
                device_id="dev_a",
                version=1,
                wrapped=proto.wrap_device_key(
                    b"\x09" * 32, DEV_KEY, connector_id="con_1", device_id="dev_a", version=1
                ),
            )
            reply = proto.DeviceKeysReply(
                connector_id="con_1", request_ts=req.ts, ts=req.ts, keys=[entry]
            )
            return httpx.Response(200, json=proto.sign_request(KEY, reply).model_dump(mode="json"))

        cloud = CloudClient("https://api", CRED, client=http(handler))
        assert await cloud.fetch_device_keys() == {}

    async def test_forwarder_accepts_old_or_new_key_during_overlap_then_forgets(self) -> None:
        class Sink:
            got: list[str] = []  # noqa: RUF012

            async def deliver(self, device_id: str, payload: bytes) -> None:
                self.got.append(device_id)

        sink = Sink()
        forwarder = CommandForwarder({}, sink)
        new_key = b"\x08" * 32
        forwarder.update_keys({DEVICE: [new_key, DEV_KEY]})
        for key in (DEV_KEY, new_key):
            env = protocol.build_command(
                key, device_id=DEVICE, command_id="command-1", state=True, duration_s=None
            )
            assert await forwarder.handle(env.model_dump_json()) is None
        bad = protocol.build_command(
            b"\x01" * 32, device_id=DEVICE, command_id="command-1", state=True, duration_s=None
        )
        assert await forwarder.handle(bad.model_dump_json()) is not None
        forwarder.forget({DEVICE})
        env = protocol.build_command(
            new_key, device_id=DEVICE, command_id="command-1", state=True, duration_s=None
        )
        assert await forwarder.handle(env.model_dump_json()) is not None

    async def test_runtime_sync_replaces_keys_and_forgets_revoked(self) -> None:
        class Sink:
            async def deliver(self, device_id: str, payload: bytes) -> None: ...

        class KeyCloud(FakeCloud):
            keys: dict[str, list[bytes]] = {}  # noqa: RUF012

            async def fetch_device_keys(self) -> dict[str, list[bytes]]:
                if self.fail:
                    raise CloudError("down")
                return self.keys

        cloud = KeyCloud()
        forwarder = CommandForwarder({}, Sink())
        runtime = Runtime(
            cloud=cloud,  # type: ignore[arg-type]
            agent=Agent(cloud, StateQueue(), []),  # type: ignore[arg-type]
            queue=StateQueue(),
            forwarder=forwarder,
        )
        cloud.keys = {"dev_a": [DEV_KEY], "dev_b": [DEV_KEY]}
        assert await runtime.sync_keys_once() == 2
        cloud.fail = True
        assert await runtime.sync_keys_once() == 0
        assert forwarder.device_ids() == {"dev_a", "dev_b"}
        cloud.fail = False
        cloud.keys = {"dev_a": [DEV_KEY]}
        await runtime.sync_keys_once()
        assert forwarder.device_ids() == {"dev_a"}


class TestClipUpload:
    async def test_clip_is_muxed_and_signed_over_its_digest(self) -> None:
        import hashlib

        seen: list[httpx.Request] = []
        clip = b"\x00\x00\x00\x18ftypmp42" + b"1" * 50

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(202, json={"accepted": True})

        cloud = CloudClient("https://api", CRED, client=http(handler), muxer=FakeMuxer(clip))
        await cloud.upload_clip("src_1", [b"a", b"b"], 0.0)
        request = seen[0]
        assert request.url.path == "/api/connectors/clips/src_1"
        digest = hashlib.sha256(clip).hexdigest()
        assert request.headers[proto.FRAME_HEADER_SHA256] == digest
        assert (
            proto.verify_clip_header(
                KEY,
                connector_id="con_1",
                source_id="src_1",
                ts=int(request.headers[proto.FRAME_HEADER_TS]),
                signature=request.headers[proto.FRAME_HEADER_SIGNATURE],
                sha256=digest,
            )
            is None
        )
        assert request.content == clip

    async def test_without_muxer_or_on_mux_failure_the_clip_is_rejected_locally(self) -> None:
        from visionpilot_connector.clips import ClipMuxError

        cloud = CloudClient("https://api", CRED, client=http(lambda r: httpx.Response(500)))
        with pytest.raises(CloudRejected):
            await cloud.upload_clip("s", [b"a"], 0.0)
        failing = CloudClient(
            "https://api",
            CRED,
            client=http(lambda r: httpx.Response(500)),
            muxer=FakeMuxer(ClipMuxError("boom")),
        )
        with pytest.raises(CloudRejected):
            await failing.upload_clip("s", [b"a"], 0.0)

    async def test_uploader_falls_back_to_the_newest_frame(self) -> None:
        class Sink:
            def __init__(self, clip_error: Exception | None) -> None:
                self.clip_error = clip_error
                self.frames: list[bytes] = []
                self.clips = 0

            async def upload_clip(self, source_id, frames, captured_at) -> None:  # noqa: ANN001
                if self.clip_error:
                    raise self.clip_error
                self.clips += 1

            async def upload_frame(self, source_id, jpeg, captured_at, motion=0.0) -> None:  # noqa: ANN001
                self.frames.append(jpeg)

        ok = Sink(None)
        uploader = QueuedUploader(ok, FrameQueue(max_items=5, max_bytes=1000))  # type: ignore[arg-type]
        await uploader.upload_clip("s", [b"1", b"2"], 0.0)
        assert ok.clips == 1 and ok.frames == [] and uploader.clips_sent == 1
        for err in (CloudRejected("no"), CloudError("down")):
            sink = Sink(err)
            uploader = QueuedUploader(sink, FrameQueue(max_items=5, max_bytes=1000))  # type: ignore[arg-type]
            await uploader.upload_clip("s", [b"1", b"2"], 0.0)
            assert sink.frames == [b"2"] or len(uploader._queue) == 1  # noqa: SLF001
