"""CLI: ``visionpilot-connector claim <token>`` once, then ``visionpilot-connector run``."""

from __future__ import annotations

import asyncio
import logging
import sys

from visionpilot_core import connector as proto

from .agent import Agent
from .clips import FfmpegClipMuxer
from .cloud import CloudClient, CloudError, claim
from .commands import CommandForwarder
from .config import Settings, load_credential, load_device_keys, save_credential
from .discovery import DiscoveryRunner
from .edge import EdgeSelector, EdgeStats, HogPersonDetector, MotionGate
from .frame_queue import FrameQueue
from .gateways import BleBridge, LocalMqttBridge
from .masks import PolygonMask, load_masks
from .relay import RtspRelay, SubprocessFfmpegRunner
from .runtime import Runtime
from .state_queue import StateQueue
from .uploader import QueuedUploader


async def _claim(settings: Settings, token: str) -> int:
    try:
        credential = await claim(settings.API_URL, token)
    except CloudError as exc:
        print(f"claim failed: {exc}", file=sys.stderr)
        return 1
    save_credential(settings, credential)
    print(f"connector {credential.connector_id} registered")
    return 0


async def _run(settings: Settings) -> int:
    credential = load_credential(settings)
    org_id = settings.ORG_ID or credential.org_id
    muxer = (
        FfmpegClipMuxer(settings.FFMPEG_PATH, settings.CLIP_FPS)
        if settings.CLIP_UPLOAD_ENABLED
        else None
    )
    cloud = CloudClient(settings.API_URL, credential, muxer=muxer)
    capabilities: list[proto.Capability] = ["rtsp_relay"]
    queue = StateQueue(
        settings.STATE_QUEUE_MAX, settings.STATE_QUEUE_PATH or settings.STATE_DIR / "state.db"
    )

    mqtt_client = None
    mqtt_bridge = None
    sink = _Sink()
    forwarder = CommandForwarder(load_device_keys(settings.DEVICE_KEYS_FILE), sink)
    if settings.LOCAL_MQTT_URL:
        if not org_id:
            print("org id unknown: re-claim or set CONNECTOR_ORG_ID", file=sys.stderr)
            return 1
        from .mqtt_client import AiomqttGateway

        mqtt_client = AiomqttGateway(
            settings.LOCAL_MQTT_URL,
            org_id,
            username=settings.LOCAL_MQTT_USERNAME,
            password=settings.LOCAL_MQTT_PASSWORD,
            ca_file=settings.LOCAL_MQTT_CA_FILE,
        )
        mqtt_bridge = LocalMqttBridge(mqtt_client, queue, forwarder, org_id)
        sink.target = mqtt_bridge
        capabilities.append("mqtt_gateway")

    ble_bridge = None
    if settings.BLE_ENABLED:
        from .ble import BleakGateway

        ble_bridge = BleBridge(BleakGateway(), queue, org_id)
        capabilities.append("ble_gateway")

    # Masking is mandatory when configured: without OpenCV the connector refuses to start
    # rather than upload frames it was told to mask.
    mask = PolygonMask(load_masks(settings.MASKS_FILE)) if settings.MASKS_FILE else None
    edge_stats = EdgeStats()
    select_factory = None
    if settings.EDGE_ENABLED:
        detector = HogPersonDetector() if settings.EDGE_REQUIRE_PERSON else None

        def select_factory(source_id: str) -> EdgeSelector:  # noqa: ARG001
            return EdgeSelector(
                MotionGate(threshold=settings.EDGE_MOTION_THRESHOLD), detector, edge_stats
            )

    uploader = QueuedUploader(
        cloud,
        FrameQueue(
            max_items=settings.FRAME_QUEUE_MAX_ITEMS,
            max_bytes=settings.FRAME_QUEUE_MAX_BYTES,
            path=settings.FRAME_QUEUE_PATH or settings.STATE_DIR / "frames.db",
        ),
    )
    relay = RtspRelay(
        SubprocessFfmpegRunner(settings.FFMPEG_PATH),
        uploader,
        min_interval_s=settings.RELAY_MIN_INTERVAL_S,
        clip_frames=settings.RELAY_CLIP_FRAMES,
        mask=mask,
        select_factory=select_factory,
    )
    agent = Agent(cloud, queue, capabilities)
    runtime = Runtime(
        cloud=cloud,
        agent=agent,
        queue=queue,
        forwarder=forwarder,
        uploader=uploader,
        relay=relay,
        mqtt=mqtt_bridge,
        ble=ble_bridge,
        ble_addresses=settings.BLE_SENSOR_ADDRESSES,
        poll_interval_s=settings.COMMAND_POLL_INTERVAL_S,
        ble_interval_s=settings.BLE_POLL_INTERVAL_S,
        keys_interval_s=settings.DEVICE_KEYS_REFRESH_S if settings.DEVICE_KEYS_FROM_CLOUD else None,
        discovery=DiscoveryRunner(cloud) if settings.DISCOVERY_ENABLED else None,
        discovery_interval_s=settings.DISCOVERY_POLL_INTERVAL_S,
    )
    stop = asyncio.Event()
    if mqtt_client is not None:
        await mqtt_client.start()
    try:
        await runtime.run(stop)
    finally:
        if mqtt_client is not None:
            await mqtt_client.stop()
        await cloud.aclose()
    return 0


class _Sink:
    """``DeviceSink`` bound to the local MQTT bridge once it exists. Never queues."""

    def __init__(self) -> None:
        self.target: LocalMqttBridge | None = None

    async def deliver(self, device_id: str, payload: bytes) -> None:
        if self.target is None:
            raise RuntimeError("no local broker configured")
        await self.target.deliver(device_id, payload)


def run(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO)
    args = argv if argv is not None else sys.argv[1:]
    settings = Settings()
    if len(args) == 2 and args[0] == "claim":
        raise SystemExit(asyncio.run(_claim(settings, args[1])))
    if args == ["run"]:
        raise SystemExit(asyncio.run(_run(settings)))
    print("usage: visionpilot-connector claim <token> | run", file=sys.stderr)
    raise SystemExit(2)
