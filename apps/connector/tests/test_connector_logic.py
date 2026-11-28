"""Connector logic with fakes: no network, no ffmpeg, no BLE adapter, no broker."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from visionpilot_core import connector as proto
from visionpilot_core.devices import protocol, topics
from visionpilot_core.devices.protocol import Rejection

from visionpilot_connector.agent import Agent
from visionpilot_connector.cloud import CloudError
from visionpilot_connector.commands import CommandForwarder
from visionpilot_connector.gateways import (
    BleAdvert,
    BleBridge,
    BleReading,
    LocalMessage,
    LocalMqttBridge,
)
from visionpilot_connector.relay import RtspRelay, ffmpeg_args
from visionpilot_connector.state_queue import QueueRefused, StateQueue

KEY = bytes.fromhex("11" * 32)
OTHER_KEY = bytes.fromhex("22" * 32)
DEVICE = "dev_abc"
ORG = "org_1"


def _command(
    key: bytes = KEY, *, ttl: int = 30, now: datetime | None = None, nonce: str | None = None
):
    return protocol.build_command(
        key,
        device_id=DEVICE,
        command_id="cmd-00000001",
        state=True,
        duration_s=5,
        ttl_seconds=ttl,
        now=now,
        nonce=nonce,
    )


class FakeSink:
    def __init__(self) -> None:
        self.delivered: list[tuple[str, bytes]] = []

    async def deliver(self, device_id: str, payload: bytes) -> None:
        self.delivered.append((device_id, payload))


class TestCommandVerification:
    async def test_valid_command_is_forwarded(self) -> None:
        sink = FakeSink()
        forwarder = CommandForwarder({DEVICE: KEY}, sink)
        assert await forwarder.handle(_command().model_dump_json()) is None
        assert [d for d, _ in sink.delivered] == [DEVICE]

    async def test_invalid_signature_is_rejected_and_not_forwarded(self) -> None:
        sink = FakeSink()
        forwarder = CommandForwarder({DEVICE: KEY}, sink)
        forged = _command(OTHER_KEY).model_dump_json()
        assert await forwarder.handle(forged) is Rejection.BAD_SIGNATURE
        assert sink.delivered == []

    async def test_tampered_params_are_rejected(self) -> None:
        sink = FakeSink()
        forwarder = CommandForwarder({DEVICE: KEY}, sink)
        data = json.loads(_command().model_dump_json())
        data["params"]["duration_s"] = 3000
        assert await forwarder.handle(json.dumps(data)) is Rejection.BAD_SIGNATURE
        assert sink.delivered == []

    async def test_unknown_device_malformed_expired_and_replayed(self) -> None:
        sink = FakeSink()
        forwarder = CommandForwarder({DEVICE: KEY}, sink)
        other = protocol.build_command(
            KEY, device_id="dev_zzz", command_id="cmd-00000002", state=False, duration_s=None
        )
        assert await forwarder.handle(other.model_dump_json()) is Rejection.BAD_SIGNATURE
        assert await forwarder.handle("not json") is Rejection.MALFORMED
        old = datetime.now(UTC) - timedelta(minutes=5)
        assert await forwarder.handle(_command(now=old).model_dump_json()) is Rejection.EXPIRED
        first = _command(nonce="nonce-0000001")
        assert await forwarder.handle(first.model_dump_json()) is None
        assert await forwarder.handle(first.model_dump_json()) is Rejection.REPLAY
        assert len(sink.delivered) == 1


class TestStateQueueNeverHoldsCommands:
    def _state_topic(self, leaf: str = topics.STATE) -> str:
        return topics.topic(ORG, DEVICE, leaf)

    def test_command_topic_is_refused(self) -> None:
        queue = StateQueue()
        with pytest.raises(QueueRefused):
            queue.put(topics.cmd_topic(ORG, DEVICE), b"{}", received_at=1)
        assert len(queue) == 0

    def test_command_shaped_payload_on_state_topic_is_refused(self) -> None:
        queue = StateQueue()
        payload = _command().model_dump_json().encode()
        with pytest.raises(QueueRefused):
            queue.put(self._state_topic(), payload, received_at=1)
        with pytest.raises(QueueRefused):
            queue.put(self._state_topic(), b'{"action":"relay.set","params":{}}', received_at=1)
        assert len(queue) == 0

    def test_state_is_queued_and_oldest_dropped_when_full(self) -> None:
        queue = StateQueue(max_items=2)
        for i in range(3):
            queue.put(
                self._state_topic(), json.dumps({"relay_on": bool(i)}).encode(), received_at=i
            )
        assert len(queue) == 2
        assert queue.dropped == 1

    async def test_flush_sends_only_state_and_keeps_failed_batches(self) -> None:
        queue = StateQueue()
        queue.put(self._state_topic(), b'{"relay_on":true}', received_at=1)
        queue.put(self._state_topic(topics.HEARTBEAT), b'{"online":true}', received_at=2)

        async def failing(_items: list) -> None:
            raise RuntimeError("offline")

        assert await queue.flush(failing) == 0
        assert len(queue) == 2

        sent: list = []

        async def ok(items: list) -> None:
            sent.extend(items)

        assert await queue.flush(ok) == 2
        assert {i.leaf for i in sent} <= {topics.STATE, topics.HEARTBEAT}
        assert len(queue) == 0


class FakeMqtt:
    def __init__(self) -> None:
        self.inbox: list[LocalMessage] = []
        self.published: list[tuple[str, bytes]] = []

    async def poll(self) -> list[LocalMessage]:
        messages, self.inbox = self.inbox, []
        return messages

    async def publish(self, topic: str, payload: bytes) -> None:
        self.published.append((topic, payload))


class TestLocalMqttBridge:
    async def test_outage_queues_state_but_drops_commands(self) -> None:
        gateway = FakeMqtt()
        queue = StateQueue()
        bridge = LocalMqttBridge(gateway, queue, CommandForwarder({DEVICE: KEY}, FakeSink()), ORG)
        gateway.inbox = [
            LocalMessage(topics.topic(ORG, DEVICE, topics.STATE), b'{"relay_on":true}'),
            LocalMessage(topics.cmd_topic(ORG, DEVICE), _command().model_dump_json().encode()),
            LocalMessage("garbage/topic", b"x"),
        ]
        assert await bridge.pump() == 1  # no cloud involved
        assert bridge.refused == 2
        assert len(queue) == 1

        # Back online: the flush sends the one state item. No command is ever replayed.
        sent: list = []

        async def send(items: list) -> None:
            sent.extend(items)

        await queue.flush(send)
        assert [i.leaf for i in sent] == [topics.STATE]

    async def test_verified_command_reaches_the_command_topic(self) -> None:
        gateway = FakeMqtt()
        bridge = LocalMqttBridge(
            gateway, StateQueue(), CommandForwarder({DEVICE: KEY}, FakeSink()), ORG
        )
        forwarder = CommandForwarder({DEVICE: KEY}, bridge)
        assert await forwarder.handle(_command().model_dump_json()) is None
        assert gateway.published[0][0] == topics.cmd_topic(ORG, DEVICE)
        assert await forwarder.handle(_command(OTHER_KEY).model_dump_json()) is not None
        assert len(gateway.published) == 1


class FakeBle:
    def __init__(self) -> None:
        self.provisioned: list[tuple[str, str]] = []

    async def scan(self, seconds: float) -> list[BleAdvert]:
        return [BleAdvert("AA:BB", "vp-relay", -60)]

    async def provision(self, address: str, setup_code: str, payload: bytes) -> bool:
        self.provisioned.append((address, setup_code))
        return setup_code == "123456"

    async def read(self, address: str) -> BleReading | None:
        if address != "AA:BB":
            return None
        return BleReading(address, DEVICE, {"temp_c": 21.5, "open": False})


class TestBleBridge:
    async def test_discover_provision_and_relay_state(self) -> None:
        gateway = FakeBle()
        queue = StateQueue()
        bridge = BleBridge(gateway, queue, ORG)
        assert [a.address for a in await bridge.discover()] == ["AA:BB"]
        assert await bridge.provision("AA:BB", "123456", b"{}") is True
        assert await bridge.provision("AA:BB", "000000", b"{}") is False
        assert await bridge.relay_reading("AA:BB") is True
        assert await bridge.relay_reading("ZZ") is False
        assert len(queue) == 1


class FakeFfmpeg:
    def __init__(self, frames: list[bytes]) -> None:
        self._frames = frames
        self.urls: list[str] = []

    async def frames(self, url: str, fps: float) -> AsyncIterator[bytes]:
        self.urls.append(url)
        for frame in self._frames:
            yield frame


class FakeUploader:
    def __init__(self) -> None:
        self.frames: list[tuple[str, bytes]] = []
        self.clips: list[list[bytes]] = []

    async def upload_frame(
        self, source_id: str, jpeg: bytes, captured_at: float, motion: float = 0.0
    ) -> None:
        self.frames.append((source_id, jpeg))

    async def upload_clip(self, source_id: str, frames: list[bytes], captured_at: float) -> None:
        self.clips.append(frames)


class Clock:
    def __init__(self, step: float) -> None:
        self.now = 0.0
        self.step = step

    def __call__(self) -> float:
        self.now += self.step
        return self.now


SOURCE = proto.AssignedSource(
    source_id="src_1", url="rtsp://10.0.0.5/s", sample_fps=3.0, burst_fps=10.0
)


class TestRtspRelay:
    async def test_selects_frames_by_interval(self) -> None:
        uploader = FakeUploader()
        relay = RtspRelay(FakeFfmpeg([b"a", b"b", b"c", b"d"]), uploader, min_interval_s=2.0)
        stats = await relay.run_source(SOURCE, clock=Clock(1.0))
        assert stats.seen == 4
        assert [f for _, f in uploader.frames] == [b"a", b"c"]

    async def test_mask_runs_before_upload(self) -> None:
        uploader = FakeUploader()
        relay = RtspRelay(
            FakeFfmpeg([b"raw"]), uploader, min_interval_s=0, mask=lambda jpeg, _sid: b"masked"
        )
        await relay.run_source(SOURCE, clock=Clock(1.0))
        assert uploader.frames == [("src_1", b"masked")]

    async def test_failing_mask_drops_the_frame(self) -> None:
        def broken(_jpeg: bytes, _sid: str) -> bytes:
            raise RuntimeError("mask failed")

        uploader = FakeUploader()
        relay = RtspRelay(FakeFfmpeg([b"raw1", b"raw2"]), uploader, min_interval_s=0, mask=broken)
        stats = await relay.run_source(SOURCE, clock=Clock(1.0))
        assert uploader.frames == [] and uploader.clips == []
        assert stats.masked_failures == 2

    async def test_clip_contains_masked_recent_frames(self) -> None:
        uploader = FakeUploader()
        relay = RtspRelay(
            FakeFfmpeg([b"1", b"2", b"3"]),
            uploader,
            min_interval_s=2.0,
            clip_frames=2,
            mask=lambda jpeg, _sid: b"m" + jpeg,
        )
        await relay.run_source(SOURCE, clock=Clock(1.0))
        assert uploader.frames == []
        assert uploader.clips == [[b"m1"], [b"m2", b"m3"]]

    async def test_select_hook_can_veto(self) -> None:
        uploader = FakeUploader()
        relay = RtspRelay(
            FakeFfmpeg([b"a", b"b"]), uploader, min_interval_s=0, select=lambda _f, _s: False
        )
        await relay.run_source(SOURCE, clock=Clock(1.0))
        assert uploader.frames == []

    def test_ffmpeg_command_pulls_the_given_url_and_writes_to_a_pipe(self) -> None:
        args = ffmpeg_args("ffmpeg", "rtsp://10.0.0.5/s", 3.0)
        assert args[args.index("-i") + 1] == "rtsp://10.0.0.5/s"
        assert args[-1] == "-"


class TestHeartbeatProtocol:
    def test_signed_heartbeat_verifies_and_tamper_fails(self) -> None:
        beat = proto.build_heartbeat(KEY, connector_id="con_1", version="1", uptime_s=5)
        assert proto.verify_heartbeat(KEY, beat, expected_connector_id="con_1") is None
        assert (
            proto.verify_heartbeat(OTHER_KEY, beat, expected_connector_id="con_1")
            is Rejection.BAD_SIGNATURE
        )
        forged = beat.model_copy(update={"queue_depth": 99})
        assert (
            proto.verify_heartbeat(KEY, forged, expected_connector_id="con_1")
            is Rejection.BAD_SIGNATURE
        )
        assert (
            proto.verify_heartbeat(KEY, beat, expected_connector_id="con_2")
            is Rejection.WRONG_DEVICE
        )

    def test_stale_heartbeat_is_expired(self) -> None:
        old = datetime.now(UTC) - timedelta(minutes=10)
        beat = proto.build_heartbeat(KEY, connector_id="con_1", version="1", uptime_s=5, now=old)
        assert proto.verify_heartbeat(KEY, beat, expected_connector_id="con_1") is Rejection.EXPIRED

    def test_reply_must_match_request(self) -> None:
        reply = proto.build_reply(KEY, connector_id="con_1", request_ts=10, sources=[SOURCE])
        assert proto.verify_reply(KEY, reply, expected_connector_id="con_1", request_ts=10) is None
        assert proto.verify_reply(KEY, reply, expected_connector_id="con_1", request_ts=11)
        assert proto.verify_reply(OTHER_KEY, reply, expected_connector_id="con_1", request_ts=10)


class FakeCloud:
    def __init__(self, fail: bool) -> None:
        self.fail = fail

    async def heartbeat(
        self, *, queue_depth: int, capabilities: list[proto.Capability]
    ) -> proto.HeartbeatReply:
        if self.fail:
            raise CloudError("down")
        return proto.HeartbeatReply(connector_id="con_1", request_ts=1, ts=1, sources=[SOURCE])


class TestAgent:
    async def test_keeps_last_assignment_when_cloud_is_down(self) -> None:
        cloud = FakeCloud(fail=False)
        agent = Agent(cloud, StateQueue(), ["rtsp_relay"])  # type: ignore[arg-type]
        await agent.tick()
        assert agent.online and agent.sources == [SOURCE]
        cloud.fail = True
        await agent.tick()
        assert not agent.online and agent.sources == [SOURCE]
