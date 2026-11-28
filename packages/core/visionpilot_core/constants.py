"""Stream names, consumer groups, and key builders.

The only shared vocabulary between the API and the workers, so it lives in one module that
all of them import.
"""

from __future__ import annotations

from typing import Final


class Streams:
    """Redis Stream names."""

    #: ingest -> inference: frames that survived Stage 0 motion gating.
    CANDIDATES: Final = "vp:candidates"
    #: inference -> api: raw cascade output, awaiting preset interpretation.
    EVENTS: Final = "vp:events"
    #: api -> ingest: cut a clip from the ring buffer.
    CLIP_REQUESTS: Final = "vp:clips:requests"
    #: ingest -> api: clip muxed and uploaded.
    CLIPS_READY: Final = "vp:clips:ready"
    #: api -> ingest + api: configuration changed.
    SOURCE_CONTROL: Final = "vp:sources:control"
    #: ingest -> api: per-camera liveness and tamper findings.
    CAMERA_HEALTH: Final = "vp:cameras:health"


class ConsumerGroups:
    """One group per logical consumer of a stream."""

    INFERENCE: Final = "inference-workers"
    API_EVENTS: Final = "api-event-consumer"
    API_CLIPS: Final = "api-clip-consumer"
    API_CONTROL: Final = "api-control-consumer"
    API_HEALTH: Final = "api-camera-health-consumer"
    INGEST_CLIPS: Final = "ingest-clip-workers"
    INGEST_CONTROL: Final = "ingest-control-workers"


class RedisKeys:
    """Non-stream state."""

    #: Set of source ids the fleet should currently be watching.
    ACTIVE_SOURCES: Final = "vp:sources:active"
    #: Active ModelRouting table. Workers read routing from here rather than holding
    #: database credentials.
    MODEL_ROUTING: Final = "vp:model-routing"

    @staticmethod
    def trigger_bundle(source_id: str) -> str:
        return f"vp:bundle:{source_id}"

    @staticmethod
    def trigger_cooldown(trigger_id: str) -> str:
        """Suppression gate. TTL equals the trigger's cooldown_seconds."""
        return f"vp:cooldown:{trigger_id}"

    @staticmethod
    def dwell(trigger_id: str, subject_key: str) -> str:
        """Dwell timer for the loitering preset, per trigger and subject."""
        return f"vp:dwell:{trigger_id}:{subject_key}"

    @staticmethod
    def burst_mode(source_id: str) -> str:
        """Tells ingest to sample faster. TTL-based, so it lapses on its own."""
        return f"vp:burst:{source_id}"

    @staticmethod
    def source_heartbeat(source_id: str) -> str:
        return f"vp:heartbeat:{source_id}"

    @staticmethod
    def vlm_spend_window(org_id: str, bucket: str) -> str:
        """Stage 3 spend counter per org, for budget alarms."""
        return f"vp:spend:{org_id}:{bucket}"

    @staticmethod
    def quota_block(org_id: str, metric: str) -> str:
        """Set by the API while an org is over a hard limit. The inference worker reads it
        before an expensive call, so it needs no database access."""
        return f"vp:quota-block:{org_id}:{metric}"


class StorageKeys:
    """Object key layout. Prefixed by org so lifecycle rules can be set per tenant."""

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
    def connector_clip(org_id: str, source_id: str, captured_at_ms: int, digest: str) -> str:
        """Clip uploaded by a connector. Under the org prefix so tenant lifecycle rules apply.

        The digest prefix keeps two clips signed in the same second from overwriting each other.
        """
        return f"{org_id}/{source_id}/connector-clips/{captured_at_ms}-{digest[:12]}.mp4"

    @staticmethod
    def candidate_frame(source_id: str, captured_at_ms: int) -> str:
        """Frames awaiting evaluation.

        Under a dedicated prefix because most never become events. Set an object-lifecycle
        rule of ~1 day here: the retention reaper only knows about frames promoted to an
        Event, so without the rule the unpromoted majority accumulates forever.
        """
        return f"_candidates/{source_id}/{captured_at_ms}.jpg"


#: Frames of the same real-world occurrence inside one bucket collapse into a single Event.
DEDUP_BUCKET_SECONDS: Final = 10

#: Signed media URL lifetime. Short by design — clips show inside someone's premises.
SIGNED_URL_TTL_SECONDS: Final = 300

#: Longer lifetime for clips linked from an email, which may be opened minutes later.
CLIP_URL_TTL_SECONDS: Final = 3600
