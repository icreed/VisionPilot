"""Pydantic mirrors of the Zod wire contracts.

Field names are camelCase to match the JSON on the wire exactly. No aliasing, so a
mismatch fails loudly at parse time instead of quietly defaulting.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class _Strict(BaseModel):
    # Reject unknown fields. If the TypeScript side adds one, the worker should fail
    # visibly on deploy rather than silently ignore data it was meant to act on.
    model_config = ConfigDict(extra="forbid")


# ---------------- geometry ----------------


class Point(_Strict):
    x: Annotated[float, Field(ge=0, le=1)]
    y: Annotated[float, Field(ge=0, le=1)]


class Box(_Strict):
    """Normalised 0..1 coordinates, so a resolution change does not invalidate zones."""

    x1: float
    y1: float
    x2: float
    y2: float


class ZoneRef(_Strict):
    id: str
    name: str
    polygon: Annotated[list[Point], Field(min_length=3)]


# ---------------- model outputs ----------------


class Detection(_Strict):
    label: str
    confidence: Annotated[float, Field(ge=0, le=1)]
    box: Box
    trackId: str | None = None


class Keypoint(_Strict):
    name: str
    x: float
    y: float
    confidence: Annotated[float, Field(ge=0, le=1)]


class Pose(_Strict):
    box: Box
    confidence: Annotated[float, Field(ge=0, le=1)]
    keypoints: list[Keypoint]
    trackId: str | None = None


class VlmVerdict(_Strict):
    matches: bool
    confidence: Annotated[float, Field(ge=0, le=1)]
    explanation: str


# ---------------- inference plan ----------------


class Stage1Request(_Strict):
    stage: Literal["STAGE_1_DETECT"]
    capability: Literal["OBJECT_DETECTION"]
    classes: list[str]
    minConfidence: Annotated[float, Field(ge=0, le=1)]


class Stage2Request(_Strict):
    stage: Literal["STAGE_2_SPECIALIST"]
    capability: Literal["POSE_ESTIMATION"]
    minConfidence: Annotated[float, Field(ge=0, le=1)]


class Stage3Request(_Strict):
    stage: Literal["STAGE_3_VLM"]
    capability: Literal["VISION_LANGUAGE"]
    prompt: str
    userContext: str | None = None
    maxFrames: Annotated[int, Field(gt=0)]
    # Declarative cost gate, authored by the preset: skip the VLM call unless a Stage 1
    # detection registers against one of the trigger's zones by at least this ratio.
    # Without it, someone walking past *outside* the zone would buy a VLM call on every
    # sampled frame. Expressed in the plan rather than hardcoded in the worker so the
    # preset stays the only thing that decides — the worker just applies the number.
    # None disables the gate.
    requireZoneOverlap: Annotated[float, Field(ge=0, le=1)] | None = None


StageRequest = Annotated[
    Stage1Request | Stage2Request | Stage3Request,
    Field(discriminator="stage"),
]


class InferencePlan(_Strict):
    """Precomputed by the API from a preset's ``buildInferencePlan``.

    Workers execute this and never decide *what* to run — that is preset logic and
    lives only in TypeScript.
    """

    stages: list[StageRequest]


# ---------------- schedule ----------------


class TimeRange(_Strict):
    from_: str = Field(alias="from")
    to: str

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class Schedule(_Strict):
    tz: str | None = None
    days: list[int] | None = None
    ranges: list[TimeRange] | None = None


# ---------------- config cache ----------------


class TriggerBundleEntry(_Strict):
    id: str
    presetId: str
    enabled: bool
    confidenceThreshold: Annotated[float, Field(ge=0, le=1)]
    cooldownSeconds: Annotated[int, Field(ge=0)]
    contextPrompt: str | None = None
    config: dict[str, Any]
    schedule: Schedule | None = None
    zones: list[ZoneRef]
    plan: InferencePlan


class TriggerBundle(_Strict):
    v: Literal[1]
    sourceId: str
    orgId: str
    # Decrypted by the API; held only in worker memory, never logged or persisted.
    streamUrl: str
    sampleFps: Annotated[float, Field(gt=0)]
    burstFps: Annotated[float, Field(gt=0)]
    timezone: str
    triggers: list[TriggerBundleEntry]
    revision: int


# ---------------- ingest -> inference ----------------


class CandidateFrame(_Strict):
    v: Literal[1]
    sourceId: str
    orgId: str
    capturedAtMs: int
    frameKey: str
    frameWidth: Annotated[int, Field(gt=0)]
    frameHeight: Annotated[int, Field(gt=0)]
    motionScore: Annotated[float, Field(ge=0, le=1)]
    triggerIds: Annotated[list[str], Field(min_length=1)]


# ---------------- inference -> api ----------------


class BindingIds(_Strict):
    OBJECT_DETECTION: str | None = None
    POSE_ESTIMATION: str | None = None
    VISION_LANGUAGE: str | None = None


class InferenceResult(_Strict):
    """Raw cascade output. Deliberately carries no verdict.

    The API runs the preset's ``interpret()`` over this to decide
    matched/confidence/summary.
    """

    v: Literal[1]
    orgId: str
    sourceId: str
    triggerId: str
    capturedAtMs: int
    deepestStage: Literal[
        "STAGE_0_MOTION",
        "STAGE_1_DETECT",
        "STAGE_2_SPECIALIST",
        "STAGE_3_VLM",
    ]
    frameKey: str
    frameWidth: Annotated[int, Field(gt=0)]
    frameHeight: Annotated[int, Field(gt=0)]
    motionScore: Annotated[float, Field(ge=0, le=1)] | None = None
    detections: list[Detection] | None = None
    poses: list[Pose] | None = None
    vlm: VlmVerdict | None = None
    bindingIds: BindingIds | None = None
    latencyMs: float | None = None
    errors: list[str] | None = None


# ---------------- clips ----------------


class ClipRequest(_Strict):
    v: Literal[1]
    eventId: str
    orgId: str
    sourceId: str
    centerMs: int
    preSeconds: Annotated[float, Field(ge=0, le=30)]
    postSeconds: Annotated[float, Field(ge=0, le=30)]
    storageKey: str


class ClipReady(_Strict):
    v: Literal[1]
    eventId: str
    ok: bool
    storageKey: str | None = None
    durationMs: int | None = None
    bytes: int | None = None
    width: int | None = None
    height: int | None = None
    error: str | None = None


# ---------------- fleet control ----------------


class SourceControl(_Strict):
    v: Literal[1]
    action: Literal["UPSERT", "REMOVE", "RELOAD_TRIGGERS"]
    sourceId: str
    orgId: str


# ---------------- model routing ----------------

Capability = Literal["OBJECT_DETECTION", "POSE_ESTIMATION", "VISION_LANGUAGE"]


class ModelRoutingEntry(_Strict):
    bindingId: str
    # None = the default binding for this capability.
    presetId: str | None = None
    capability: Capability
    provider: Literal[
        "INTERNAL_YOLO",
        "INTERNAL_POSE",
        "VLM_ANTHROPIC",
        "VLM_OPENAI",
        "VLM_GOOGLE",
    ]
    modelRef: str
    params: dict[str, Any]


class ModelRouting(_Strict):
    """Active bindings, published to Redis by the API.

    Workers read routing from here rather than querying Postgres directly: it keeps
    database credentials out of the GPU workers, and means model rollout is a single
    write the whole fleet picks up at once.
    """

    v: Literal[1]
    revision: int
    entries: list[ModelRoutingEntry]
