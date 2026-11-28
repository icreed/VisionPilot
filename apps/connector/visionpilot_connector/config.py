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
    FFMPEG_PATH: str = "ffmpeg"
    #: Minimum seconds between uploaded frames per camera.
    RELAY_MIN_INTERVAL_S: float = 2.0
    #: Frames kept per camera to build a clip around a selected frame. 0 disables clips.
    RELAY_CLIP_FRAMES: int = 0
    STATE_QUEUE_MAX: int = 5000


class Credential(BaseModel):
    """What ``claim`` stores: the connector id and its signing key."""

    model_config = ConfigDict(extra="forbid")

    connector_id: str
    signing_key: str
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
