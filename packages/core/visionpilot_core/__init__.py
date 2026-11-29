"""VisionPilot shared core.

Imported by the API and by both workers, which is the whole point: detection rules, action
handlers, contracts, and geometry exist exactly once. Under the previous TypeScript API this
package was a Pydantic *mirror* of Zod schemas, kept aligned by a dedicated test suite —
roughly 1,500 lines of pure overhead that the FastAPI move deleted.

Layout:
  enums      domain enumerations, shared by the ORM and the API schemas
  contracts  Redis Streams payloads and preset input/output
  presets    the detection-rule registry      <- add a detection rule here
  actions    the trigger-action registry      <- add a trigger action here
  geometry   zone maths
  schedule   active-window evaluation
  crypto     credential encryption, hashing, token generation
  dedup      dedup keys, idempotency keys, retry backoff
  bus        Redis Streams helper
  state      cross-frame preset memory
"""

from . import actions, contracts, enums, presets
from .bus import Bus
from .constants import (
    CLIP_URL_TTL_SECONDS,
    DEDUP_BUCKET_SECONDS,
    SIGNED_URL_TTL_SECONDS,
    ConsumerGroups,
    RedisKeys,
    StorageKeys,
    Streams,
)
from .contracts import (
    BindingIds,
    Box,
    CameraHealthReport,
    CandidateFrame,
    ClipReady,
    ClipRequest,
    Detection,
    InferencePlan,
    InferenceResult,
    Keypoint,
    ModelRouting,
    ModelRoutingEntry,
    ModelUsage,
    Point,
    Pose,
    PresetVerdict,
    PrivacyMaskRef,
    Schedule,
    SourceControl,
    Stage1Request,
    Stage2Request,
    Stage3Request,
    StageResults,
    TamperFinding,
    TimeRange,
    TriggerBundle,
    TriggerBundleEntry,
    VlmVerdict,
    ZoneRef,
)
from .crypto import (
    KeyConfigurationError,
    SecretDecryptionError,
    decrypt_secret,
    encrypt_secret,
    generate_api_key,
    generate_refresh_token,
    redact_stream_url,
    safe_compare,
    sha256_hex,
)
from .dedup import backoff_delay_seconds, build_dedup_key, build_idempotency_key
from .enums import (
    ActionTier,
    ActionType,
    Capability,
    DeliveryStatus,
    DeviceStatus,
    DeviceTransport,
    EventStatus,
    FeedbackVerdict,
    MediaKind,
    MediaStatus,
    ModelProvider,
    PipelineStage,
    PlatformRole,
    PresetCategory,
    SourceKind,
    SourceStatus,
    UserRole,
    ZoneRequirement,
)
from .geometry import (
    box_overlap_ratio,
    clamp01,
    ground_anchor,
    overlaps_any_zone,
    point_in_polygon,
)
from .schedule import is_within_schedule
from .state import InMemoryPresetState, PresetState, RedisPresetState

__all__ = [
    # submodules
    "actions",
    "contracts",
    "enums",
    "presets",
    # bus + constants
    "Bus",
    "CLIP_URL_TTL_SECONDS",
    "ConsumerGroups",
    "DEDUP_BUCKET_SECONDS",
    "RedisKeys",
    "SIGNED_URL_TTL_SECONDS",
    "StorageKeys",
    "Streams",
    # enums
    "ActionTier",
    "ActionType",
    "Capability",
    "DeliveryStatus",
    "DeviceStatus",
    "DeviceTransport",
    "EventStatus",
    "FeedbackVerdict",
    "MediaKind",
    "MediaStatus",
    "ModelProvider",
    "PipelineStage",
    "PlatformRole",
    "PresetCategory",
    "SourceKind",
    "SourceStatus",
    "UserRole",
    "ZoneRequirement",
    # contracts
    "BindingIds",
    "ModelUsage",
    "Box",
    "CandidateFrame",
    "ClipReady",
    "ClipRequest",
    "Detection",
    "InferencePlan",
    "InferenceResult",
    "Keypoint",
    "ModelRouting",
    "ModelRoutingEntry",
    "Point",
    "Pose",
    "PresetVerdict",
    "Schedule",
    "SourceControl",
    "CameraHealthReport",
    "TamperFinding",
    "Stage1Request",
    "Stage2Request",
    "Stage3Request",
    "StageResults",
    "TimeRange",
    "PrivacyMaskRef",
    "TriggerBundle",
    "TriggerBundleEntry",
    "VlmVerdict",
    "ZoneRef",
    # crypto
    "KeyConfigurationError",
    "SecretDecryptionError",
    "decrypt_secret",
    "encrypt_secret",
    "generate_api_key",
    "generate_refresh_token",
    "redact_stream_url",
    "safe_compare",
    "sha256_hex",
    # dedup
    "backoff_delay_seconds",
    "build_dedup_key",
    "build_idempotency_key",
    # geometry
    "box_overlap_ratio",
    "clamp01",
    "ground_anchor",
    "overlaps_any_zone",
    "point_in_polygon",
    # schedule + state
    "InMemoryPresetState",
    "is_within_schedule",
    "PresetState",
    "RedisPresetState",
]
