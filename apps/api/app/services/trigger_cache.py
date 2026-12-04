"""Publishes camera configuration and model routing to Redis for the workers.

Why a cache rather than letting workers query Postgres: at 1,000 cameras and 3fps they would
otherwise issue thousands of config reads per second for data that changes a few times a day.
It also keeps database credentials out of the GPU workers entirely.

This is where each preset's ``build_plan`` is called. Under the TypeScript API that mattered
enormously — it was the only way to keep detection logic out of Python. Now it is simply the
efficient place to do it, since the plan is identical for every frame until config changes.
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy.orm import selectinload
from visionpilot_core import Bus
from visionpilot_core.constants import RedisKeys
from visionpilot_core.contracts import (
    ModelRouting,
    ModelRoutingEntry,
    PrivacyMaskRef,
    Schedule,
    TriggerBundle,
    TriggerBundleEntry,
    ZoneRef,
)
from visionpilot_core.crypto import SecretDecryptionError, decrypt_secret
from visionpilot_core.enums import Capability, SourceKind, SourceStatus
from visionpilot_core.presets import UnknownPresetError, require_preset

from ..config import get_settings
from ..db import session_scope
from ..models import CameraSource, ModelBinding, Organization, PrivacyMask, Trigger
from . import feedback_learning
from .flags import EvalContext

log = logging.getLogger(__name__)


class TriggerCache:
    def __init__(self, bus: Bus, flags=None) -> None:  # noqa: ANN001
        self.bus = bus
        #: ``FlagService`` used to decide per org whether few-shot examples are attached.
        self.flags = flags
        self._revision = int(time.time() * 1000)

    # ------------------------------------------------------------------ bundles

    async def publish_source(self, source_id: str) -> None:
        """Build and cache the bundle for one camera."""
        settings = get_settings()

        async with session_scope() as session:
            source = (
                await session.execute(
                    sa.select(CameraSource)
                    .where(CameraSource.id == source_id)
                    .options(
                        selectinload(CameraSource.triggers).selectinload(Trigger.zones),
                    )
                )
            ).scalar_one_or_none()

            # A CONNECTOR source is pulled from the customer LAN by the connector, never by
            # cloud ingest, so it gets no bundle (and its LAN URL is never decrypted here).
            if (
                source is None
                or source.status is SourceStatus.DISABLED
                or source.kind is SourceKind.CONNECTOR
            ):
                await self.bus.client.delete(RedisKeys.trigger_bundle(source_id))
                await self.bus.client.srem(RedisKeys.ACTIVE_SOURCES, source_id)  # type: ignore[misc]  # redis stubs type sets as sync|async
                return

            try:
                stream_url = decrypt_secret(
                    source.encrypted_url, settings.CREDENTIAL_ENCRYPTION_KEY
                )
            except SecretDecryptionError as exc:
                # Almost always a rotated or mismatched encryption key. Surface it on the source
                # so the user sees a real reason instead of a camera that never connects.
                log.error("cannot decrypt stream URL for source %s: %s", source_id, exc)
                source.status = SourceStatus.ERROR
                source.last_error_at = datetime.now(UTC)
                source.last_error_text = (
                    "Stored credentials could not be decrypted. Re-enter the stream URL."
                )
                return

            entries: list[TriggerBundleEntry] = []
            fewshot_block: str | None = None
            if self.flags is not None:
                plan_id = (
                    await session.execute(
                        sa.select(Organization.plan).where(Organization.id == source.org_id)
                    )
                ).scalar_one_or_none()
                if await self.flags.is_enabled(
                    session,
                    feedback_learning.FEWSHOT_FLAG,
                    EvalContext(org_id=source.org_id, plan=plan_id),
                ):
                    fewshot_block = await feedback_learning.render_for_source(
                        session, source.org_id, source.id
                    )

            for trigger in source.triggers:
                if not trigger.enabled:
                    continue
                try:
                    preset = require_preset(trigger.preset_id)
                except UnknownPresetError:
                    # A trigger referencing a preset that no longer exists, e.g. after a
                    # rolled-back deploy. Skip it rather than poisoning the whole bundle.
                    log.warning(
                        "trigger %s references unknown preset %r; skipped",
                        trigger.id,
                        trigger.preset_id,
                    )
                    continue

                try:
                    config = preset.parse_config(trigger.config)
                    plan = preset.build_plan(config, trigger.context_prompt)
                    entries.append(
                        TriggerBundleEntry(
                            id=trigger.id,
                            preset_id=trigger.preset_id,
                            enabled=trigger.enabled,
                            confidence_threshold=trigger.confidence_threshold,
                            cooldown_seconds=trigger.cooldown_seconds,
                            context_prompt=trigger.context_prompt,
                            config=preset.dump_config(config),
                            schedule=(
                                Schedule.model_validate(trigger.schedule)
                                if trigger.schedule
                                else None
                            ),
                            zones=[
                                ZoneRef.model_validate(
                                    {
                                        "id": z.id,
                                        "name": z.name,
                                        "polygon": list(z.polygon or []),
                                    }
                                )
                                for z in trigger.zones
                            ],
                            plan=plan,
                            fewshot_block=fewshot_block,
                        )
                    )
                except Exception as exc:  # noqa: BLE001
                    log.warning(
                        "trigger %s has an invalid config and was skipped: %s",
                        trigger.id,
                        exc,
                    )

            # Masks apply whenever they exist, whatever the flag says: removing the editor must
            # never silently un-hide a region someone chose to hide.
            mask_rows = (
                (
                    await session.execute(
                        sa.select(PrivacyMask)
                        .where(PrivacyMask.source_id == source.id)
                        .order_by(PrivacyMask.id)
                    )
                )
                .scalars()
                .all()
            )
            masks = [
                PrivacyMaskRef.model_validate({"mode": m.mode, "polygon": list(m.polygon or [])})
                for m in mask_rows
            ]

            self._revision += 1
            bundle = TriggerBundle(
                source_id=source.id,
                org_id=source.org_id,
                stream_url=stream_url,
                kind=source.kind.value,
                sample_fps=source.sample_fps,
                burst_fps=source.burst_fps,
                timezone=source.timezone,
                triggers=entries,
                masks=masks,
                revision=self._revision,
            )

        await self.bus.client.set(
            RedisKeys.trigger_bundle(source.id),
            bundle.model_dump_json(by_alias=True, exclude_none=True),
        )
        await self.bus.client.sadd(RedisKeys.ACTIVE_SOURCES, source.id)  # type: ignore[misc]

    async def remove_source(self, source_id: str) -> None:
        await self.bus.client.delete(RedisKeys.trigger_bundle(source_id))
        await self.bus.client.srem(RedisKeys.ACTIVE_SOURCES, source_id)  # type: ignore[misc]

    async def republish_all(self) -> None:
        """Full reconcile.

        A safety net for the event-driven path: mutations nudge the workers immediately, but a
        nudge can be lost if Redis blips at the wrong moment. Periodic reconciliation means the
        worst case is a minute of staleness rather than a camera silently running an old rule
        set until someone notices.
        """
        async with session_scope() as session:
            ids = (
                (
                    await session.execute(
                        sa.select(CameraSource.id).where(
                            CameraSource.status != SourceStatus.DISABLED,
                            CameraSource.kind != SourceKind.CONNECTOR,
                        )
                    )
                )
                .scalars()
                .all()
            )

        for source_id in ids:
            try:
                await self.publish_source(source_id)
            except Exception as exc:  # noqa: BLE001
                log.error("could not publish bundle for %s: %s", source_id, exc)

        # Authoritative set, so a worker can notice a source removed while it was disconnected.
        pipe = self.bus.client.pipeline()
        pipe.delete(RedisKeys.ACTIVE_SOURCES)
        if ids:
            pipe.sadd(RedisKeys.ACTIVE_SOURCES, *ids)
        await pipe.execute()

        await self.publish_model_routing()

    # ------------------------------------------------------------------ routing

    async def publish_model_routing(self) -> None:
        """Publish the active routing table for the inference workers.

        Cached rather than queried so activating a new binding propagates to the whole fleet as
        one Redis write instead of a rolling restart.
        """
        async with session_scope() as session:
            bindings = (
                (
                    await session.execute(
                        sa.select(ModelBinding)
                        .where(ModelBinding.is_active.is_(True))
                        .order_by(ModelBinding.version.desc())
                    )
                )
                .scalars()
                .all()
            )

        routing = ModelRouting(
            revision=int(time.time() * 1000),
            entries=[
                ModelRoutingEntry(
                    binding_id=b.id,
                    preset_id=b.preset_id,
                    capability=b.capability,
                    provider=b.provider.value,
                    model_ref=b.model_ref,
                    params=dict(b.params or {}),
                )
                for b in bindings
            ],
        )

        await self.bus.client.set(
            RedisKeys.MODEL_ROUTING,
            routing.model_dump_json(by_alias=True, exclude_none=True),
        )

        # An unbound capability means those presets cannot run at all, so it is worth a warning
        # rather than a silent gap discovered when alerts stop arriving.
        covered = {e.capability for e in routing.entries if e.preset_id is None}
        for capability in Capability:
            if capability not in covered:
                log.warning(
                    "no active default ModelBinding for %s; presets needing it cannot run",
                    capability.value,
                )
