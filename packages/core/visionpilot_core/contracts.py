"""Pipeline contracts: the payloads that travel over Redis Streams.

These used to be mirrors of Zod schemas, kept aligned by a dedicated test suite. Now that
the API and the workers are all Python, they are simply *the* definition — imported
directly by producer and consumer, so drift is impossible rather than merely tested for.

Naming is snake_case throughout. Nothing outside the Python services reads these; the
HTTP layer has its own schemas that emit camelCase for the browser.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .enums import Capability, PipelineStage


class _Model(BaseModel):
    # Reject unknown fields. A field added by a newer producer should fail loudly on an
    # older consumer during a rolling deploy, not be silently ignored.
    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------- geometry


class Point(_Model):
    """Normalised frame coordinate, so zones survive a resolution change."""

    x: Annotated[float, Field(ge=0, le=1)]
    y: Annotated[float, Field(ge=0, le=1)]


class Box(_Model):
    """Axis-aligned box in normalised coordinates."""

    x1: float
    y1: float
    x2: float
    y2: float

    @property
    def width(self) -> float:
        return max(0.0, self.x2 - self.x1)

    @property
    def height(self) -> float:
        return max(0.0, self.y2 - self.y1)

    @property
    def area(self) -> float:
        return self.width * self.height


class ZoneRef(_Model):
    id: str
    name: str
    polygon: Annotated[list[Point], Field(min_length=3)]


class PrivacyMaskRef(_Model):
    """A region ingest hides before a frame is analysed, stored or sent anywhere (P5-24)."""

    mode: Literal["black", "blur"] = "black"
    #: Normalised 0..1 corners, so a resolution change does not move the mask.
    polygon: Annotated[list[Point], Field(min_length=3, max_length=64)]


# ---------------------------------------------------------------- model output


class Detection(_Model):
    #: COCO-style class label, e.g. "person", "car".
    label: str
    confidence: Annotated[float, Field(ge=0, le=1)]
    box: Box
    #: Stable across frames when the worker is tracking.
    track_id: str | None = None


class Keypoint(_Model):
    name: str
    x: float
    y: float
    confidence: Annotated[float, Field(ge=0, le=1)]


class Pose(_Model):
    box: Box
    confidence: Annotated[float, Field(ge=0, le=1)]
    keypoints: list[Keypoint]
    track_id: str | None = None

    def keypoint(self, name: str) -> Keypoint | None:
        return next((k for k in self.keypoints if k.name == name), None)


class VlmVerdict(_Model):
    """Structured judgement required back from a vision-language model."""

    matches: bool
    confidence: Annotated[float, Field(ge=0, le=1)]
    #: One user-facing sentence. Must never name the model or provider.
    explanation: str


# ---------------------------------------------------------------- inference plan


class Stage1Request(_Model):
    stage: Literal[PipelineStage.STAGE_1_DETECT] = PipelineStage.STAGE_1_DETECT
    capability: Literal[Capability.OBJECT_DETECTION] = Capability.OBJECT_DETECTION
    #: Early exit if none of these classes are present above min_confidence.
    classes: list[str]
    min_confidence: Annotated[float, Field(ge=0, le=1)]


class Stage2Request(_Model):
    stage: Literal[PipelineStage.STAGE_2_SPECIALIST] = PipelineStage.STAGE_2_SPECIALIST
    capability: Literal[Capability.POSE_ESTIMATION] = Capability.POSE_ESTIMATION
    min_confidence: Annotated[float, Field(ge=0, le=1)]


class Stage3Request(_Model):
    stage: Literal[PipelineStage.STAGE_3_VLM] = PipelineStage.STAGE_3_VLM
    capability: Literal[Capability.VISION_LANGUAGE] = Capability.VISION_LANGUAGE
    #: Preset-authored question, with the user's context already interpolated.
    prompt: str
    user_context: str | None = None
    max_frames: Annotated[int, Field(gt=0)] = 1
    #: Declarative cost gate: skip the VLM call unless a Stage 1 detection registers
    #: against one of the trigger's zones by at least this ratio. Stage 3 is the only
    #: stage that costs money per invocation, and without this a person walking past
    #: *outside* the monitored zone buys a call on every sampled frame. Authored by the
    #: preset so the worker only evaluates a number and never makes the decision.
    require_zone_overlap: Annotated[float, Field(ge=0, le=1)] | None = None


StageRequest = Annotated[
    Stage1Request | Stage2Request | Stage3Request,
    Field(discriminator="stage"),
]


class InferencePlan(_Model):
    """What a preset asks the cascade to run.

    Never names a model — it declares capabilities, and the ModelRouter resolves each to a
    concrete binding. That indirection is what keeps model names off every user-facing
    surface.
    """

    stages: list[StageRequest] = Field(default_factory=list)

    def stage1(self) -> Stage1Request | None:
        return next((s for s in self.stages if isinstance(s, Stage1Request)), None)

    def stage2(self) -> Stage2Request | None:
        return next((s for s in self.stages if isinstance(s, Stage2Request)), None)

    def stage3(self) -> Stage3Request | None:
        return next((s for s in self.stages if isinstance(s, Stage3Request)), None)


# ---------------------------------------------------------------- schedule


class TimeRange(_Model):
    # `from` is a Python keyword, hence the alias.
    start: str = Field(alias="from")
    end: str = Field(alias="to")

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class Schedule(_Model):
    #: IANA zone, e.g. "Africa/Lagos". Falls back to the source's timezone.
    tz: str | None = None
    #: ISO weekdays, 1 = Monday .. 7 = Sunday. Empty or omitted = every day.
    days: list[int] | None = None
    #: Empty or omitted = all day.
    ranges: list[TimeRange] | None = None

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


# ---------------------------------------------------------------- config cache


class TriggerBundleEntry(_Model):
    id: str
    preset_id: str
    enabled: bool
    confidence_threshold: Annotated[float, Field(ge=0, le=1)]
    cooldown_seconds: Annotated[int, Field(ge=0)]
    context_prompt: str | None = None
    #: Already validated against the preset's config model by the API.
    config: dict[str, Any] = Field(default_factory=dict)
    schedule: Schedule | None = None
    zones: list[ZoneRef] = Field(default_factory=list)
    plan: InferencePlan
    #: Pre-rendered, sanitised, delimited few-shot DATA block for this camera's VLM prompt
    #: (feature.fewshot_examples). Built by the API from this tenant's examples only.
    fewshot_block: str | None = None


class TriggerBundle(_Model):
    """Everything a worker needs about one camera, cached in Redis by the API.

    Cached rather than queried: at 1,000 cameras and 3fps the workers would otherwise
    issue thousands of config reads per second for data that changes a few times a day.
    """

    version: Literal[1] = 1
    source_id: str
    org_id: str
    #: Decrypted by the API; held only in worker memory, never logged or persisted.
    stream_url: str
    #: ``SourceKind`` value. Selects the ffmpeg input arguments; RTSP is the default so bundles
    #: cached before this field existed keep working.
    kind: str = "RTSP_DIRECT"
    sample_fps: Annotated[float, Field(gt=0)]
    burst_fps: Annotated[float, Field(gt=0)]
    timezone: str = "UTC"
    triggers: list[TriggerBundleEntry] = Field(default_factory=list)
    #: Privacy masks ingest must apply to every frame of this camera.
    masks: list[PrivacyMaskRef] = Field(default_factory=list)
    #: Bumped on every publish so a worker can detect a stale cache.
    revision: int


# ---------------------------------------------------------------- ingest -> inference


class CandidateFrame(_Model):
    """A frame that survived Stage 0 motion gating."""

    version: Literal[1] = 1
    source_id: str
    org_id: str
    #: Capture time at the camera, not processing time.
    captured_at_ms: int
    #: Object key of the JPEG in S3/R2.
    frame_key: str
    frame_width: Annotated[int, Field(gt=0)]
    frame_height: Annotated[int, Field(gt=0)]
    #: 0..1 fraction of the frame that changed.
    motion_score: Annotated[float, Field(ge=0, le=1)]
    #: Triggers to evaluate; already schedule-filtered by ingest.
    trigger_ids: Annotated[list[str], Field(min_length=1)]


# ---------------------------------------------------------------- inference -> api


class BindingIds(_Model):
    """Which binding served each capability, for per-model quality stats and rollback."""

    object_detection: str | None = None
    pose_estimation: str | None = None
    vision_language: str | None = None


class ModelUsage(_Model):
    """One model call (or batch share) and what it cost, for per-tenant cost tracking.

    ``cost_micros`` is millionths of a US dollar, taken from the ``cost_micros_per_call`` key of
    the serving binding's params. A binding without that key reports zero, which the margin
    report shows as zero rather than guessing.
    """

    kind: Literal["detect", "pose", "vlm", "fewshot"]
    binding_id: str | None = None
    calls: Annotated[int, Field(ge=1)] = 1
    #: Prompt tokens added by attached few-shot examples (``kind == "fewshot"`` only).
    tokens: Annotated[int, Field(ge=0)] = 0
    cost_micros: Annotated[int, Field(ge=0)] = 0


class InferenceResult(_Model):
    """Raw cascade output for one (frame, trigger) pair.

    Deliberately carries no verdict. The API runs the preset's ``interpret()`` over this to
    decide matched/confidence/summary, so the rule exists in exactly one place.
    """

    version: Literal[1] = 1
    org_id: str
    source_id: str
    trigger_id: str
    captured_at_ms: int
    #: Deepest stage actually executed — the cascade audit trail.
    deepest_stage: PipelineStage
    frame_key: str
    frame_width: Annotated[int, Field(gt=0)]
    frame_height: Annotated[int, Field(gt=0)]
    motion_score: Annotated[float, Field(ge=0, le=1)] | None = None

    detections: list[Detection] | None = None
    poses: list[Pose] | None = None
    vlm: VlmVerdict | None = None

    binding_ids: BindingIds | None = None
    #: Model calls made for this pair, for metering and cost tracking.
    model_usage: list[ModelUsage] | None = None
    #: Total wall-clock ms in the cascade; watch for GPU saturation.
    latency_ms: float | None = None
    #: Non-fatal stage errors, so a partial result is still actionable.
    errors: list[str] | None = None


# ---------------------------------------------------------------- clips


class ClipRequest(_Model):
    version: Literal[1] = 1
    event_id: str
    org_id: str
    source_id: str
    #: Clip is centred here; ingest cuts [center - pre, center + post].
    center_ms: int
    pre_seconds: Annotated[float, Field(ge=0, le=30)]
    post_seconds: Annotated[float, Field(ge=0, le=30)]
    #: Destination key, so the API can persist the row before the clip exists.
    storage_key: str


class ClipReady(_Model):
    version: Literal[1] = 1
    event_id: str
    ok: bool
    storage_key: str | None = None
    duration_ms: int | None = None
    size_bytes: int | None = None
    width: int | None = None
    height: int | None = None
    error: str | None = None


# ---------------------------------------------------------------- fleet control


class SourceControl(_Model):
    version: Literal[1] = 1
    action: Literal["UPSERT", "REMOVE", "RELOAD_TRIGGERS"]
    source_id: str
    org_id: str


# ---------------------------------------------------------------- camera health


class TamperFinding(_Model):
    """One tamper detector result. ``kind`` is BLOCKED_LENS or MOVED."""

    kind: Literal["BLOCKED_LENS", "MOVED"]
    #: Short machine-readable cause, e.g. ``dark``, ``uniform``, ``variance_loss``, ``shift``.
    reason: str
    #: Detector measurements (mean luma, variance, shift in pixels, matched fraction).
    metrics: dict[str, float] = Field(default_factory=dict)


class CameraHealthReport(_Model):
    """Sent by ingest about every ``HEALTH_REPORT_SECONDS`` for a camera producing frames."""

    version: Literal[1] = 1
    source_id: str
    org_id: str
    #: Arrival time of the newest decoded frame, in epoch milliseconds.
    last_frame_at_ms: int
    reported_at_ms: int
    #: Findings that held for the whole confirmation window. Empty means the view looks normal.
    tamper: list[TamperFinding] = Field(default_factory=list)


# ---------------------------------------------------------------- model routing


class ModelRoutingEntry(_Model):
    binding_id: str
    #: None = the default binding for this capability.
    preset_id: str | None = None
    capability: Capability
    provider: str
    model_ref: str
    params: dict[str, Any] = Field(default_factory=dict)


class ModelRouting(_Model):
    """Active bindings, published to Redis by the API.

    Workers read routing from here rather than querying Postgres: it keeps database
    credentials out of the GPU workers, and makes activating a model one write the whole
    fleet observes at once instead of a rolling restart.
    """

    version: Literal[1] = 1
    revision: int
    entries: list[ModelRoutingEntry] = Field(default_factory=list)

    def resolve(self, capability: Capability, preset_id: str) -> ModelRoutingEntry | None:
        """Preset-specific binding first, then the capability-wide default.

        That ordering is what lets an admin promote a fine-tuned checkpoint for one preset
        while everything else keeps using the general model.
        """
        specific = next(
            (e for e in self.entries if e.capability == capability and e.preset_id == preset_id),
            None,
        )
        if specific is not None:
            return specific
        return next(
            (e for e in self.entries if e.capability == capability and e.preset_id is None),
            None,
        )


# ---------------------------------------------------------------- preset I/O


class StageResults(_Model):
    """Everything the cascade gathered, handed to a preset's ``interpret()``."""

    captured_at_ms: int
    frame_width: int
    frame_height: int
    motion_score: float | None = None
    detections: list[Detection] = Field(default_factory=list)
    poses: list[Pose] = Field(default_factory=list)
    vlm: VlmVerdict | None = None


class PresetVerdict(_Model):
    """A preset's decision about one frame."""

    matched: bool
    confidence: Annotated[float, Field(ge=0, le=1)]
    #: User-facing one-liner for the event feed. Never names a model.
    summary: str
    #: Kept on the Event for threshold tuning and as fine-tuning labels.
    evidence: dict[str, Any] = Field(default_factory=dict)
    #: Preset wants frames faster — e.g. loitering has seen someone but the dwell
    #: threshold is not met yet, and 3fps quantises the measurement too coarsely.
    request_burst: bool = False
