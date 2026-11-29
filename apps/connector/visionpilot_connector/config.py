"""Connector configuration. Environment variables use the ``CONNECTOR_`` prefix.

There is deliberately no listen address or port: the connector only makes outbound calls.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from pydantic import BaseModel, ConfigDict
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="CONNECTOR_", extra="ignore")

    #: Base URL of the VisionPilot API, for example ``https://api.example.com``.
    API_URL: str = "http://localhost:4000"
    STATE_DIR: Path = Path("/var/lib/visionpilot-connector")
    #: JSON file ``{"<device_id>": "<hex signing key>"}`` of devices this connector may command.
    DEVICE_KEYS_FILE: Path | None = None
    #: Fetch device keys from the cloud (needs ``feature.connector_device_keys``). Keys stay in
    #: memory and are refreshed on this interval. Keys from DEVICE_KEYS_FILE still apply.
    DEVICE_KEYS_FROM_CLOUD: bool = False
    DEVICE_KEYS_REFRESH_S: float = 300.0
    FFMPEG_PATH: str = "ffmpeg"
    #: Upload muxed MP4 clips instead of single frames (needs RELAY_CLIP_FRAMES > 0, ffmpeg and
    #: ``feature.connector_clips``). A refused or failed clip falls back to the newest frame.
    CLIP_UPLOAD_ENABLED: bool = False
    #: Frame rate used to mux a clip from its frames.
    CLIP_FPS: float = 2.0
    #: Run WS-Discovery scans the cloud asks for (needs ``feature.connector_discovery``). The
    #: scan multicasts on the connector's own network and uploads only addresses and names.
    DISCOVERY_ENABLED: bool = False
    #: Seconds between polls for scan requests.
    DISCOVERY_POLL_INTERVAL_S: float = 10.0
    #: Minimum seconds between uploaded frames per camera.
    RELAY_MIN_INTERVAL_S: float = 2.0
    #: Frames kept per camera to build a clip around a selected frame. 0 disables clips.
    RELAY_CLIP_FRAMES: int = 0
    STATE_QUEUE_MAX: int = 5000
    #: SQLite files for the offline queues. Default: inside STATE_DIR.
    STATE_QUEUE_PATH: Path | None = None
    FRAME_QUEUE_PATH: Path | None = None
    FRAME_QUEUE_MAX_ITEMS: int = 200
    FRAME_QUEUE_MAX_BYTES: int = 50_000_000
    #: Seconds between polls of the cloud command channel.
    COMMAND_POLL_INTERVAL_S: float = 2.0
    #: Org id, only needed to override a credential claimed before the API returned it.
    ORG_ID: str | None = None
    #: Local broker, for example ``mqtt://127.0.0.1:1883``. Unset disables the MQTT gateway.
    LOCAL_MQTT_URL: str | None = None
    LOCAL_MQTT_USERNAME: str | None = None
    LOCAL_MQTT_PASSWORD: str | None = None
    LOCAL_MQTT_CA_FILE: str | None = None
    #: Enables the BLE gateway (needs the ``ble`` extra and a BLE adapter).
    BLE_ENABLED: bool = False
    #: Addresses of BLE devices whose readings are relayed as state.
    BLE_SENSOR_ADDRESSES: list[str] = []
    BLE_POLL_INTERVAL_S: float = 30.0
    #: JSON file of privacy polygons per camera. When set, masking is mandatory (fail closed).
    MASKS_FILE: Path | None = None
    #: Stage 0 motion gate and Stage 1 person check before upload (needs the ``edge`` extra).
    EDGE_ENABLED: bool = False
    EDGE_MOTION_THRESHOLD: float = 0.01
    EDGE_REQUIRE_PERSON: bool = False


class Credential(BaseModel):
    """What ``claim`` stores: the connector id and its signing key."""

    model_config = ConfigDict(extra="forbid")

    connector_id: str
    signing_key: str
    org_id: str = ""
    heartbeat_interval_s: int = 30


def credential_path(settings: Settings) -> Path:
    return settings.STATE_DIR / "credential.json"


def save_credential(settings: Settings, credential: Credential) -> None:
    path = credential_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Create with 0600 from the start so the key is never world readable, even briefly.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(credential.model_dump_json())


def load_credential(settings: Settings) -> Credential:
    return Credential.model_validate_json(credential_path(settings).read_text())


def load_device_keys(path: Path | None) -> dict[str, bytes]:
    if path is None:
        return {}
    raw = json.loads(path.read_text())
    return {str(device_id): bytes.fromhex(key) for device_id, key in raw.items()}
