"""Python mirror of the VisionPilot pipeline contracts, plus the Redis bus helper.

The authoritative definitions are the Zod schemas in
``packages/shared/src/pipeline.ts`` and ``packages/shared/src/types.ts``. These
Pydantic models mirror them so the workers validate every message they read.

Keep the two in step. A field added on one side and forgotten on the other shows up
here as a validation error on a single message rather than as silently missing data
across the fleet. ``packages/contracts-py/tests`` exists to catch exactly that drift.
"""

from .bus import Bus
from .constants import (
    CONSUMER_GROUPS,
    DEDUP_BUCKET_SECONDS,
    REDIS_KEYS,
    STORAGE_KEYS,
    STREAMS,
)
from .geometry import (
    box_overlap_ratio,
    ground_anchor,
    overlaps_any_zone,
    point_in_polygon,
)
from .messages import (
    BindingIds,
    Box,
    CandidateFrame,
    Capability,
    ClipReady,
    ClipRequest,
    Detection,
    InferencePlan,
    InferenceResult,
    Keypoint,
    ModelRouting,
    ModelRoutingEntry,
    Point,
    Pose,
    Schedule,
    SourceControl,
    Stage1Request,
    Stage2Request,
    Stage3Request,
    TimeRange,
    TriggerBundle,
    TriggerBundleEntry,
    VlmVerdict,
    ZoneRef,
)
from .schedule import is_within_schedule

__all__ = [
    "BindingIds",
    "Box",
    "box_overlap_ratio",
    "Bus",
    "CandidateFrame",
    "Capability",
    "ClipReady",
    "ClipRequest",
    "CONSUMER_GROUPS",
    "DEDUP_BUCKET_SECONDS",
    "Detection",
    "ground_anchor",
    "InferencePlan",
    "InferenceResult",
    "is_within_schedule",
    "Keypoint",
    "ModelRouting",
    "ModelRoutingEntry",
    "overlaps_any_zone",
    "Point",
    "point_in_polygon",
    "Pose",
    "REDIS_KEYS",
    "Schedule",
    "SourceControl",
    "Stage1Request",
    "Stage2Request",
    "Stage3Request",
    "STORAGE_KEYS",
    "STREAMS",
    "TimeRange",
    "TriggerBundle",
    "TriggerBundleEntry",
    "VlmVerdict",
    "ZoneRef",
]
