"""Worker configuration, read from the shared root .env."""

from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=("../../.env", ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    REDIS_URL: str = "redis://localhost:6379"

    # Object storage
    S3_ENDPOINT: str = "http://localhost:9000"
    S3_REGION: str = "auto"
    S3_BUCKET: str = "visionpilot-media"
    S3_ACCESS_KEY_ID: str = "visionpilot"
    S3_SECRET_ACCESS_KEY: str = "visionpilot"

    # Sampling
    INGEST_SAMPLE_FPS: float = 3.0
    INGEST_BURST_FPS: float = 10.0

    # Ring buffer / clips
    RING_BUFFER_SECONDS: int = 30
    RING_BUFFER_DIR: str = "/tmp/visionpilot/ringbuffer"
    CLIP_PRE_SECONDS: float = 5.0
    CLIP_POST_SECONDS: float = 5.0
    SEGMENT_SECONDS: int = 2

    # Stage 0 motion gating
    MOTION_THRESHOLD: float = 0.004
    MOTION_PIXEL_DELTA: int = 22
    MOTION_ANALYSIS_WIDTH: int = 320

    # Analysis frame size handed to the models. 1280 wide is enough for person
    # detection at typical camera distances and keeps JPEG upload cost down.
    ANALYSIS_WIDTH: int = 1280
    JPEG_QUALITY: int = 80

    FFMPEG_BINARY: str = "ffmpeg"
    # RTSP over TCP by default: UDP loses packets on congested links and produces
    # corrupt frames that look like motion.
    RTSP_TRANSPORT: str = "tcp"

    # Reconnect backoff for a camera that keeps dropping.
    RECONNECT_BASE_SECONDS: float = 2.0
    RECONNECT_MAX_SECONDS: float = 60.0

    # Camera health reports (liveness for offline alerts, tamper findings)
    HEALTH_REPORT_SECONDS: float = 30.0
    TAMPER_ENABLED: bool = True
    TAMPER_ANALYSIS_WIDTH: int = 160
    TAMPER_SAMPLE_SECONDS: float = 2.0
    TAMPER_CONFIRM_SECONDS: float = 30.0

    LOG_LEVEL: str = "info"


settings = Settings()
