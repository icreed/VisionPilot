"""Inference worker configuration."""

from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=("../../.env", ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    REDIS_URL: str = "redis://localhost:6379"

    S3_ENDPOINT: str = "http://localhost:9000"
    S3_REGION: str = "auto"
    S3_BUCKET: str = "visionpilot-media"
    S3_ACCESS_KEY_ID: str = "visionpilot"
    S3_SECRET_ACCESS_KEY: str = "visionpilot"

    INFERENCE_DEVICE: str = "cpu"  # cpu | cuda
    # Frames per GPU call. Batching is what turns 3,000 fps of arriving frames into a
    # handful of GPU calls; see ARCHITECTURE.md §2.
    INFERENCE_BATCH_SIZE: int = 8
    # How long to wait for a batch to fill before running a short one. Latency/throughput
    # knob: too high and alerts feel sluggish, too low and the GPU idles between calls.
    BATCH_WINDOW_MS: int = 150

    # Stage 3 providers. Users never see these names; admin binds them per preset.
    ANTHROPIC_API_KEY: str = ""
    OPENAI_API_KEY: str = ""
    GOOGLE_API_KEY: str = ""
    VLM_TIMEOUT_SECONDS: float = 20.0

    # Longest side the VLM receives. Smaller costs fewer tokens; 1024 is enough for a
    # model to judge posture and context in a surveillance frame.
    VLM_MAX_IMAGE_EDGE: int = 1024

    LOG_LEVEL: str = "info"


settings = Settings()
