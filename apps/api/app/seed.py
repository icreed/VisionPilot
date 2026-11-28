"""Seeds a working demo tenant plus the default model bindings.

Doubles as a reference for how the pieces fit: one camera, three triggers (one per MVP preset),
each with email and SMS actions, and a zone the triggers reference.

Run: make seed
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from typing import Any

import sqlalchemy as sa
from visionpilot_core.actions import require_action_handler
from visionpilot_core.crypto import encrypt_secret, redact_stream_url
from visionpilot_core.enums import (
    ActionType,
    Capability,
    ModelProvider,
    PlatformRole,
    SourceKind,
    SourceStatus,
    UserRole,
)
from visionpilot_core.presets import require_preset

from .config import get_settings
from .db import dispose_engine, session_scope
from .models import (
    CameraSource,
    ModelBinding,
    Organization,
    Trigger,
    TriggerAction,
    User,
    Zone,
)
from .security import hash_password

log = logging.getLogger("seed")

DEMO_PASSWORD = "visionpilot-dev"

# Points at the synthetic RTSP camera from docker-compose, so the pipeline is exercisable with
# no hardware. Override with SEED_RTSP_URL for a real camera.
RTSP_URL = os.getenv("SEED_RTSP_URL", "rtsp://localhost:8554/test")

BINDINGS: list[dict[str, Any]] = [
    {
        "preset_id": None,
        "capability": Capability.OBJECT_DETECTION,
        "provider": ModelProvider.INTERNAL_YOLO,
        "model_ref": os.getenv("YOLO_DETECT_WEIGHTS", "yolo11n.pt"),
        "params": {"imgsz": 640, "iou": 0.45, "halfPrecision": True},
        "notes": "Default Stage 1 gate for every preset.",
    },
    {
        "preset_id": None,
        "capability": Capability.POSE_ESTIMATION,
        "provider": ModelProvider.INTERNAL_POSE,
        "model_ref": os.getenv("YOLO_POSE_WEIGHTS", "yolo11n-pose.pt"),
        "params": {"imgsz": 640},
        "notes": "Stage 2 specialist, used by fall_detected.",
    },
    {
        "preset_id": None,
        "capability": Capability.VISION_LANGUAGE,
        "provider": ModelProvider.VLM_ANTHROPIC,
        "model_ref": "claude-sonnet-4-20250514",
        "params": {"maxTokens": 512, "temperature": 0},
        "notes": 'Stage 3 default. Serves every "Add Context" evaluation.',
    },
    {
        # Demonstrates a preset-specific override taking precedence over the default.
        "preset_id": "fall_detected",
        "capability": Capability.VISION_LANGUAGE,
        "provider": ModelProvider.VLM_ANTHROPIC,
        "model_ref": "claude-sonnet-4-20250514",
        "params": {"maxTokens": 512, "temperature": 0, "confidenceFloor": 0.45},
        "notes": "Tuned for recall over precision — a missed fall is worse than a false alarm.",
    },
]

TRIGGERS: list[dict[str, Any]] = [
    {
        "name": "After-hours driveway intrusion",
        "preset_id": "person_in_zone",
        "context_prompt": (
            "Ignore delivery couriers who stay on the paved path and leave within a minute."
        ),
        "config": {"classes": ["person"], "minZoneOverlap": 0.2, "useVlmContext": True},
        "confidence_threshold": 0.6,
        "cooldown_seconds": 180,
        "schedule": {"tz": "Africa/Lagos", "ranges": [{"from": "19:00", "to": "06:00"}]},
    },
    {
        "name": "Loitering near the gate",
        "preset_id": "loitering",
        "context_prompt": None,
        "config": {"dwellSeconds": 45, "classes": ["person"], "minZoneOverlap": 0.2},
        "confidence_threshold": 0.55,
        "cooldown_seconds": 300,
        "schedule": None,
    },
    {
        "name": "Person down — fall detected",
        "preset_id": "fall_detected",
        "context_prompt": (
            "The maintenance crew kneels to work on the gate motor; that is not a fall."
        ),
        "config": {"minAspectRatio": 1.2, "groundProximity": 0.75, "useVlmContext": True},
        # Lower bar on purpose: missing a real fall is far worse than a false alarm.
        "confidence_threshold": 0.45,
        "cooldown_seconds": 60,
    },
]


async def seed() -> None:
    settings = get_settings()
    print("Seeding VisionPilot…")

    async with session_scope() as session:
        # ---- model bindings (global, platform-admin owned) ----
        # Not an upsert: preset_id is nullable, and SQL treats NULL as distinct from NULL in a
        # unique index, so the compound constraint cannot match the capability-default rows.
        for spec in BINDINGS:
            existing = (
                await session.execute(
                    sa.select(ModelBinding).where(
                        ModelBinding.preset_id.is_(None)
                        if spec["preset_id"] is None
                        else ModelBinding.preset_id == spec["preset_id"],
                        ModelBinding.capability == spec["capability"],
                        ModelBinding.version == 1,
                    )
                )
            ).scalar_one_or_none()

            if existing is not None:
                existing.model_ref = spec["model_ref"]
                existing.params = spec["params"]
                existing.notes = spec["notes"]
            else:
                session.add(ModelBinding(**spec, version=1, is_active=True))
        print(f"  ✓ {len(BINDINGS)} model bindings")

        # ---- demo tenant ----
        org = (
            await session.execute(sa.select(Organization).where(Organization.slug == "demo"))
        ).scalar_one_or_none()

        if org is None:
            org = Organization(
                name="Demo Facility",
                slug="demo",
                timezone="Africa/Lagos",
                max_cameras=5,
                media_retention_days=30,
            )
            session.add(org)
            await session.flush()

        password_hash = hash_password(DEMO_PASSWORD)

        owner = (
            await session.execute(sa.select(User).where(User.email == "owner@example.com"))
        ).scalar_one_or_none()
        if owner is None:
            owner = User(
                org_id=org.id,
                email="owner@example.com",
                password_hash=password_hash,
                name="Demo Owner",
                role=UserRole.OWNER,
                phone_e164="+15550000001",
            )
            session.add(owner)
            await session.flush()

        # Platform staff. The separate platform_role is what keeps model bindings out of reach
        # of tenant admins.
        staff = (
            await session.execute(sa.select(User).where(User.email == "admin@visionpilot.io"))
        ).scalar_one_or_none()
        if staff is None:
            session.add(
                User(
                    org_id=org.id,
                    email="admin@visionpilot.io",
                    password_hash=password_hash,
                    name="Platform Admin",
                    role=UserRole.ADMIN,
                    platform_role=PlatformRole.PLATFORM_ADMIN,
                )
            )
        else:
            staff.platform_role = PlatformRole.PLATFORM_ADMIN
        print(f"  ✓ org + users (password: {DEMO_PASSWORD})")

        # ---- camera source + zone ----
        source = (
            await session.execute(
                sa.select(CameraSource).where(
                    CameraSource.org_id == org.id, CameraSource.name == "Front Gate"
                )
            )
        ).scalar_one_or_none()

        if source is None:
            source = CameraSource(
                org_id=org.id,
                name="Front Gate",
                location="Main entrance, north side",
                kind=SourceKind.RTSP_DIRECT,
                status=SourceStatus.PENDING,
                encrypted_url=encrypt_secret(RTSP_URL, settings.CREDENTIAL_ENCRYPTION_KEY),
                redacted_url=redact_stream_url(RTSP_URL),
                timezone="Africa/Lagos",
                sample_fps=3,
                burst_fps=10,
            )
            session.add(source)
            await session.flush()

        zone = (
            await session.execute(
                sa.select(Zone).where(Zone.source_id == source.id, Zone.name == "Driveway")
            )
        ).scalar_one_or_none()

        if zone is None:
            # Normalised 0..1 coordinates: lower-middle of the frame.
            zone = Zone(
                source_id=source.id,
                name="Driveway",
                color="#f59e0b",
                polygon=[
                    {"x": 0.15, "y": 0.45},
                    {"x": 0.85, "y": 0.45},
                    {"x": 0.95, "y": 0.95},
                    {"x": 0.05, "y": 0.95},
                ],
            )
            session.add(zone)
            await session.flush()
        print("  ✓ camera source + zone")

        # ---- one trigger per MVP preset ----
        created = 0
        for spec in TRIGGERS:
            already = (
                await session.execute(
                    sa.select(Trigger).where(Trigger.org_id == org.id, Trigger.name == spec["name"])
                )
            ).scalar_one_or_none()
            if already is not None:
                continue

            preset = require_preset(spec["preset_id"])
            # Round-trip through the preset's model so stored config is complete and normalised,
            # exactly as the API would write it.
            config = preset.dump_config(preset.parse_config(spec["config"]))

            trigger = Trigger(
                org_id=org.id,
                source_id=source.id,
                name=spec["name"],
                preset_id=spec["preset_id"],
                context_prompt=spec["context_prompt"],
                config=config,
                confidence_threshold=spec["confidence_threshold"],
                cooldown_seconds=spec["cooldown_seconds"],
                schedule=spec.get("schedule"),
            )
            trigger.zones = [zone]
            session.add(trigger)
            await session.flush()

            # Validate action config through the handler rather than writing raw dicts. An
            # invalid recipient written straight to the database would pass the seed and then
            # fail when the orchestrator parsed it — at 3am, on the alert that mattered.
            action_specs: list[tuple[ActionType, dict[str, Any], dict[str, Any]]] = [
                (
                    ActionType.EMAIL,
                    {
                        "recipients": [owner.email, "security@example.com"],
                        "subjectPrefix": "[VisionPilot]",
                    },
                    {"include_thumbnail": True, "include_clip": True},
                ),
                (
                    ActionType.SMS,
                    {"recipients": ["+15550000001"], "includeLink": True},
                    {
                        "include_thumbnail": False,
                        "include_clip": False,
                        # No ack within 2 minutes escalates, once a voice handler exists.
                        "escalate_after_seconds": 120,
                    },
                ),
            ]
            for position, (action_type, raw_config, extras) in enumerate(action_specs):
                handler = require_action_handler(action_type)
                session.add(
                    TriggerAction(
                        trigger_id=trigger.id,
                        type=action_type,
                        # Tier always comes from the handler, never from seed data.
                        tier=handler.tier,
                        position=position,
                        config=handler.dump_config(handler.parse_config(raw_config)),
                        **extras,
                    )
                )
            created += 1

        print(f"  ✓ {created} trigger(s), each with email + SMS actions")

    print(f"\nDone. Log in as owner@example.com / {DEMO_PASSWORD}")
    print(f"Camera source points at: {redact_stream_url(RTSP_URL)}")


def main() -> int:
    logging.basicConfig(level=logging.WARNING)
    try:
        asyncio.run(seed())
    except Exception as exc:  # noqa: BLE001
        print(f"Seed failed: {exc}", file=sys.stderr)
        return 1
    finally:
        asyncio.run(dispose_engine())
    return 0


if __name__ == "__main__":
    sys.exit(main())
