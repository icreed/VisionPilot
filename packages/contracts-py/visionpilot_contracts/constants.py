"""Stream names, consumer groups, and key builders.

Mirrors ``packages/shared/src/constants.ts``.
"""

from __future__ import annotations

from typing import Final


class STREAMS:
    """Redis Stream names."""

    CANDIDATES: Final = "vp:candidates"
    EVENTS: Final = "vp:events"
    CLIP_REQUESTS: Final = "vp:clips:requests"
    CLIPS_READY: Final = "vp:clips:ready"
    SOURCE_CONTROL: Final = "vp:sources:control"


class CONSUMER_GROUPS:
    """One group per logical consumer of a stream."""

    INFERENCE: Final = "inference-workers"
    API_EVENTS: Final = "api-event-consumer"
    API_CLIPS: Final = "api-clip-consumer"
    API_CONTROL: Final = "api-control-consumer"
    INGEST_CLIPS: Final = "ingest-clip-workers"
    INGEST_CONTROL: Final = "ingest-control-workers"


class REDIS_KEYS:
    """Key builders for non-stream state."""

    ACTIVE_SOURCES: Final = "vp:sources:active"

    @staticmethod
    def trigger_bundle(source_id: str) -> str:
        return f"vp:bundle:{source_id}"

    @staticmethod
    def trigger_cooldown(trigger_id: str) -> str:
        return f"vp:cooldown:{trigger_id}"

    @staticmethod
    def dwell(trigger_id: str, track_id: str) -> str:
        return f"vp:dwell:{trigger_id}:{track_id}"

    @staticmethod
    def burst_mode(source_id: str) -> str:
        return f"vp:burst:{source_id}"

    @staticmethod
    def source_heartbeat(source_id: str) -> str:
        return f"vp:heartbeat:{source_id}"

    #: Active ModelRouting table, published by the API. Workers read routing from here
    #: rather than holding database credentials.
    MODEL_ROUTING: Final = "vp:model-routing"


class STORAGE_KEYS:
    """Object key layout. Mirrors the TypeScript builders exactly."""

    @staticmethod
    def frame(org_id: str, source_id: str, event_id: str) -> str:
        return f"{org_id}/{source_id}/frames/{event_id}.jpg"

    @staticmethod
    def thumbnail(org_id: str, source_id: str, event_id: str) -> str:
        return f"{org_id}/{source_id}/thumbs/{event_id}.jpg"

    @staticmethod
    def clip(org_id: str, source_id: str, event_id: str) -> str:
        return f"{org_id}/{source_id}/clips/{event_id}.mp4"

    @staticmethod
    def candidate_frame(source_id: str, captured_at_ms: int) -> str:
        """Frames awaiting evaluation.

        Lives under a dedicated ``_candidates/`` prefix because most of these never
        become events. Set an object-lifecycle rule of ~1 day on this prefix: the
        retention reaper only knows about frames that were promoted to an Event, so
        without the rule the unpromoted majority would accumulate forever.
        """
        return f"_candidates/{source_id}/{captured_at_ms}.jpg"


DEDUP_BUCKET_SECONDS: Final = 10
SIGNED_URL_TTL_SECONDS: Final = 300
