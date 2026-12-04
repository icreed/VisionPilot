"""HTTP request and response models.

All inherit ``CamelModel``, so Python stays snake_case while the wire stays camelCase — the
existing Next.js client was written against the NestJS API and needs no change.

Request models validate shape only. Anything requiring the preset or action registry (config
bodies, zone membership, tier assignment) is validated in the router, where the error can name
the offending preset.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import Field, field_validator, model_validator
from visionpilot_core.contracts import Schedule
from visionpilot_core.enums import (
    ActionTier,
    ActionType,
    ArmingMode,
    ArmingSource,
    Capability,
    CommandStatus,
    ConnectorStatus,
    DeliveryStatus,
    DeviceKind,
    DeviceStatus,
    EventStatus,
    FeedbackVerdict,
    MediaKind,
    MediaStatus,
    ModelProvider,
    PipelineStage,
    PlatformRole,
    SensorKind,
    SourceKind,
    SourceStatus,
    UserRole,
)
from visionpilot_core.schema import CamelModel

# ---------------------------------------------------------------- auth


class LoginRequest(CamelModel):
    email: str
    password: str
    #: Token from the step-up (CAPTCHA) widget, needed only after the server asks for one.
    step_up_token: str | None = Field(default=None, max_length=4096)
    #: Authenticator code or a recovery code, needed once two-factor is enrolled.
    totp_code: str | None = Field(default=None, max_length=16)
    recovery_code: str | None = Field(default=None, max_length=40)


class RefreshRequest(CamelModel):
    refresh_token: str


class LogoutRequest(CamelModel):
    refresh_token: str


class ImpersonationInfo(CamelModel):
    """Present only while a support session is acting as this user. Drives the UI banner."""

    session_id: str
    actor_id: str
    expires_at: datetime


class UserOut(CamelModel):
    id: str
    org_id: str
    email: str
    role: UserRole
    platform_role: PlatformRole
    email_verified: bool = False
    two_factor_enabled: bool = False
    #: An admin role that must enrol before using anything but the enrolment routes.
    two_factor_required: bool = False
    impersonation: ImpersonationInfo | None = None


class TokenResponse(CamelModel):
    access_token: str
    refresh_token: str
    expires_in: int
    user: UserOut | None = None


# ---------------------------------------------------------------- zones


class PointIn(CamelModel):
    x: Annotated[float, Field(ge=0, le=1)]
    y: Annotated[float, Field(ge=0, le=1)]


class ZoneCreate(CamelModel):
    name: Annotated[str, Field(min_length=1, max_length=80)]
    polygon: Annotated[list[PointIn], Field(min_length=3)]
    color: Annotated[str, Field(pattern=r"^#[0-9a-fA-F]{6}$")] = "#2563eb"

    @field_validator("polygon")
    @classmethod
    def _reject_degenerate(cls, polygon: list[PointIn]) -> list[PointIn]:
        """A hairline sliver matches nothing and is almost always a drawing mistake."""
        width = max(p.x for p in polygon) - min(p.x for p in polygon)
        height = max(p.y for p in polygon) - min(p.y for p in polygon)
        if width < 0.02 or height < 0.02:
            raise ValueError("Zone is too small to be useful — draw a larger area")
        return polygon


class ZoneUpdate(CamelModel):
    name: Annotated[str, Field(min_length=1, max_length=80)] | None = None
    polygon: Annotated[list[PointIn], Field(min_length=3)] | None = None
    color: Annotated[str, Field(pattern=r"^#[0-9a-fA-F]{6}$")] | None = None


class ZoneOut(CamelModel):
    id: str
    source_id: str
    name: str
    color: str
    polygon: list[dict[str, float]]


# ---------------------------------------------------------------- sources


class SourceCreate(CamelModel):
    name: Annotated[str, Field(min_length=1, max_length=120)]
    #: Required for every kind except BROWSER_CAMERA, which gets its URL from the server.
    stream_url: Annotated[str, Field(min_length=1, max_length=500)] | None = None
    location: Annotated[str, Field(max_length=200)] | None = None
    kind: SourceKind = SourceKind.RTSP_DIRECT
    #: Required for CONNECTOR, rejected for every other kind.
    connector_id: Annotated[str, Field(min_length=1, max_length=32)] | None = None
    timezone: str = "UTC"
    sample_fps: Annotated[float, Field(ge=0.2, le=30)] = 3.0
    burst_fps: Annotated[float, Field(ge=0.2, le=30)] = 10.0

    @model_validator(mode="after")
    def _url_matches_kind(self) -> SourceCreate:
        """Scheme allow-list, and it is a security control rather than mere validation.

        Without it the field becomes an SSRF primitive: ``file://``, or ``http://`` pointed at
        a cloud metadata endpoint, fetched by our own workers from inside the VPC. MJPEG and
        HLS additionally pass the DNS-level guard in the router.
        """
        from .services.camera_sources import check_url_syntax

        if (self.kind is SourceKind.CONNECTOR) != (self.connector_id is not None):
            raise ValueError("connectorId is required for, and only allowed on, CONNECTOR sources")
        if self.kind is SourceKind.BROWSER_CAMERA:
            if self.stream_url is not None:
                raise ValueError("A browser camera has no stream URL")
            return self
        if self.stream_url is None:
            raise ValueError("Stream URL is required")
        self.stream_url = check_url_syntax(self.kind, self.stream_url)
        return self


class SourceUpdate(CamelModel):
    name: Annotated[str, Field(min_length=1, max_length=120)] | None = None
    #: Checked against the source's kind in the router.
    stream_url: Annotated[str, Field(min_length=1, max_length=500)] | None = None
    location: Annotated[str, Field(max_length=200)] | None = None
    timezone: str | None = None
    sample_fps: Annotated[float, Field(ge=0.2, le=30)] | None = None
    burst_fps: Annotated[float, Field(ge=0.2, le=30)] | None = None
    #: Explicit enable/disable. The other statuses belong to the ingest worker's connection
    #: lifecycle and are not settable by a client.
    enabled: bool | None = None


class SourceOut(CamelModel):
    """Note the absence of ``encrypted_url``. The real stream URL never leaves the service."""

    id: str
    name: str
    location: str | None
    kind: SourceKind
    status: SourceStatus
    redacted_url: str
    #: Set for CONNECTOR sources.
    connector_id: str | None = None
    width: int | None
    height: int | None
    sample_fps: float
    burst_fps: float
    timezone: str
    last_frame_at: datetime | None
    last_error_text: str | None
    created_at: datetime
    zones: list[ZoneOut] = Field(default_factory=list)
    trigger_count: int = 0
    #: ONLINE with a frame in the last 30 seconds.
    streaming: bool = False


class PublishTokenOut(CamelModel):
    """Shown once. ``whip_url`` is the endpoint the browser POSTs its SDP offer to."""

    token: str
    expires_at: datetime
    whip_url: str


class DiscoveredCameraOut(CamelModel):
    address: str
    xaddrs: list[str]
    urn: str | None = None
    name: str | None = None
    hardware: str | None = None
    location: str | None = None


class DiscoveryRequestBody(CamelModel):
    listen_seconds: Annotated[int, Field(ge=1, le=10)] = 3


class DiscoveryOut(CamelModel):
    id: str
    connector_id: str
    status: str
    listen_seconds: int
    result_count: int
    created_at: datetime
    completed_at: datetime | None = None
    expires_at: datetime


class SourceDetailOut(SourceOut):
    triggers: list[TriggerSummaryOut] = Field(default_factory=list)


# ---------------------------------------------------------------- triggers


class TriggerActionCreate(CamelModel):
    type: ActionType
    config: dict[str, Any]
    include_thumbnail: bool = True
    include_clip: bool = False
    escalate_after_seconds: Annotated[int, Field(ge=10, le=3600)] | None = None
    position: Annotated[int, Field(ge=0, le=50)] | None = None
    enabled: bool = True


class TriggerActionUpdate(CamelModel):
    config: dict[str, Any] | None = None
    include_thumbnail: bool | None = None
    include_clip: bool | None = None
    escalate_after_seconds: Annotated[int, Field(ge=10, le=3600)] | None = None
    position: Annotated[int, Field(ge=0, le=50)] | None = None
    enabled: bool | None = None


class TriggerActionOut(CamelModel):
    id: str
    trigger_id: str
    type: ActionType
    tier: ActionTier
    enabled: bool
    position: int
    config: dict[str, Any]
    include_thumbnail: bool
    include_clip: bool
    escalate_after_seconds: int | None


class TriggerCreate(CamelModel):
    source_id: str
    name: Annotated[str, Field(min_length=1, max_length=120)]
    preset_id: str
    #: The "Add Context" box. Capped because it is interpolated into a VLM prompt.
    context_prompt: Annotated[str, Field(max_length=2000)] | None = None
    config: dict[str, Any] | None = None
    confidence_threshold: Annotated[float, Field(ge=0, le=1)] | None = None
    cooldown_seconds: Annotated[int, Field(ge=0, le=86_400)] | None = None
    schedule: Schedule | None = None
    zone_ids: list[str] = Field(default_factory=list)
    enabled: bool = True


class TriggerUpdate(CamelModel):
    """``source_id`` and ``preset_id`` are deliberately absent.

    Moving a trigger between cameras would invalidate its zones and its dwell state; changing
    the preset would invalidate its config. Deleting and recreating is clearer than silently
    resetting either.
    """

    name: Annotated[str, Field(min_length=1, max_length=120)] | None = None
    context_prompt: Annotated[str, Field(max_length=2000)] | None = None
    config: dict[str, Any] | None = None
    confidence_threshold: Annotated[float, Field(ge=0, le=1)] | None = None
    cooldown_seconds: Annotated[int, Field(ge=0, le=86_400)] | None = None
    schedule: Schedule | None = None
    zone_ids: list[str] | None = None
    enabled: bool | None = None


class TriggerSummaryOut(CamelModel):
    id: str
    name: str
    preset_id: str
    enabled: bool


class SourceRefOut(CamelModel):
    id: str
    name: str
    status: SourceStatus


class TriggerOut(CamelModel):
    id: str
    source_id: str
    name: str
    preset_id: str
    enabled: bool
    context_prompt: str | None
    config: dict[str, Any]
    confidence_threshold: float
    cooldown_seconds: int
    schedule: dict[str, Any] | None
    zones: list[ZoneOut] = Field(default_factory=list)
    actions: list[TriggerActionOut] = Field(default_factory=list)
    source: SourceRefOut | None = None
    event_count: int = 0


# ---------------------------------------------------------------- events


class TriggerRefOut(CamelModel):
    id: str
    name: str
    preset_id: str
    #: Resolved from the registry so the browser never needs it.
    preset_label: str


class SourceBriefOut(CamelModel):
    id: str
    name: str
    location: str | None


class EventListItemOut(CamelModel):
    id: str
    status: EventStatus
    stage: PipelineStage
    confidence: float
    summary: str
    captured_at: datetime
    detected_at: datetime
    source: SourceBriefOut
    trigger: TriggerRefOut
    thumbnail_url: str | None
    has_clip: bool
    clip_pending: bool
    delivery_count: int
    has_feedback: bool


class EventPageOut(CamelModel):
    items: list[EventListItemOut]
    next_cursor: str | None


class EventMediaOut(CamelModel):
    id: str
    kind: MediaKind
    status: MediaStatus
    duration_ms: int | None
    width: int | None
    height: int | None
    fail_reason: str | None
    #: Short-lived signed URL, or null while the media is still being produced.
    url: str | None


class UserBriefOut(CamelModel):
    id: str
    name: str | None
    email: str


class DeliveryOut(CamelModel):
    id: str
    status: DeliveryStatus
    target: str
    attempts: int
    error: str | None
    sent_at: datetime | None
    acked_at: datetime | None
    confirmed_at: datetime | None
    trigger_action: TriggerActionRefOut
    confirmed_by: UserBriefOut | None = None


class TriggerActionRefOut(CamelModel):
    type: ActionType
    tier: ActionTier


class FeedbackOut(CamelModel):
    id: str
    verdict: FeedbackVerdict
    note: str | None
    user: UserBriefOut


class ModelBindingRefOut(CamelModel):
    """Capability and version only.

    Never the provider or checkpoint — tenants see "VisionPilot AI" and nothing more. Platform
    admins get the full record from the admin router.
    """

    id: str
    capability: Capability
    version: int


class EventDetailOut(CamelModel):
    id: str
    status: EventStatus
    stage: PipelineStage
    confidence: float
    summary: str
    captured_at: datetime
    detected_at: datetime
    preset_label: str
    detections: dict[str, Any]
    source: SourceOut
    trigger: TriggerOut
    media: list[EventMediaOut]
    deliveries: list[DeliveryOut]
    feedback: list[FeedbackOut]
    model_binding: ModelBindingRefOut | None


class FeedbackCreate(CamelModel):
    verdict: FeedbackVerdict
    note: Annotated[str, Field(max_length=1000)] | None = None


class TopTriggerOut(CamelModel):
    trigger_id: str
    name: str
    count: int


class EventStatsOut(CamelModel):
    window_days: int
    total: int
    by_status: dict[str, int]
    top_triggers: list[TopTriggerOut]
    false_positives: int
    #: The number to watch. Drifting down means a trigger needs tightening.
    precision_estimate: float | None


# ---------------------------------------------------------------- model bindings


class BindingCreate(CamelModel):
    capability: Capability
    provider: ModelProvider
    model_ref: Annotated[str, Field(min_length=1, max_length=200)]
    #: Null means the default binding for this capability.
    preset_id: str | None = None
    params: dict[str, Any] | None = None
    notes: Annotated[str, Field(max_length=1000)] | None = None
    #: Defaults to false so a new checkpoint can be staged before it serves traffic.
    activate: bool = False


class BindingUpdate(CamelModel):
    model_ref: Annotated[str, Field(min_length=1, max_length=200)] | None = None
    params: dict[str, Any] | None = None
    notes: Annotated[str, Field(max_length=1000)] | None = None
    is_active: bool | None = None


class BindingOut(CamelModel):
    id: str
    preset_id: str | None
    preset_label: str | None
    capability: Capability
    provider: ModelProvider
    model_ref: str
    params: dict[str, Any]
    is_active: bool
    version: int
    notes: str | None
    scope: str
    event_count: int


class ResolvedBindingOut(CamelModel):
    preset_id: str
    preset_label: str
    capability: Capability
    binding_id: str | None
    provider: ModelProvider | None
    model_ref: str | None
    version: int | None
    source: str
    #: A preset with no binding cannot run at all. Surfaced loudly on purpose.
    healthy: bool


# ---------------------------------------------------------------- misc


class OkResponse(CamelModel):
    ok: bool = True


class HealthResponse(CamelModel):
    status: str
    timestamp: datetime


class ReadyCheck(CamelModel):
    ok: bool
    detail: str | None = None


class ReadyResponse(CamelModel):
    status: str
    checks: dict[str, ReadyCheck]
    pipeline: dict[str, int | None]


# ---------------------------------------------------------------- devices


class DeviceCreate(CamelModel):
    name: Annotated[str, Field(min_length=1, max_length=120)]
    kind: DeviceKind = DeviceKind.RELAY
    #: Third-party devices only: public https URL (base URL, or a template for WEBHOOK).
    address: Annotated[str | None, Field(max_length=300)] = None
    #: Adapter settings, for example ``{"entity_id": "switch.siren"}`` or webhook method and body.
    config: dict[str, Any] = Field(default_factory=dict)
    #: Third-party token, password or header value. Write-only, stored encrypted.
    secret: Annotated[str | None, Field(max_length=500)] = None
    #: What the output does on power or connection loss. Required before any action can use
    #: the device; ``None`` means the installer has not decided yet.
    fail_safe_state: bool | None = None
    max_on_seconds: Annotated[int, Field(ge=1, le=3600)] = 300
    #: Physical devices wait for a human before acting unless the installer opts out.
    requires_confirmation: bool = True
    #: Required (true) to set ``requires_confirmation`` to false. The opt-out is audited.
    acknowledge_confirmation_opt_out: bool = False
    #: Third-party setup must state that the installer checked what the switch controls.
    confirm_target: bool = False
    #: Own relay only: reach this device through an on-site connector (needs feature.connector).
    connector_id: Annotated[str | None, Field(max_length=32)] = None


class DeviceUpdate(CamelModel):
    name: Annotated[str | None, Field(min_length=1, max_length=120)] = None
    fail_safe_state: bool | None = None
    max_on_seconds: Annotated[int | None, Field(ge=1, le=3600)] = None
    requires_confirmation: bool | None = None
    #: Required (true) to set ``requires_confirmation`` to false. The opt-out is audited.
    acknowledge_confirmation_opt_out: bool = False


class DeviceOut(CamelModel):
    id: str
    name: str
    kind: DeviceKind
    status: DeviceStatus
    #: ``own`` for our relay, ``third_party`` for adapters (lower trust, no signed ack).
    trust_tier: str
    #: Address with any query string removed, since it can carry tokens.
    address: str
    fail_safe_state: bool
    fail_safe_configured: bool
    max_on_seconds: int
    requires_confirmation: bool
    firmware_version: str | None = None
    connector_id: str | None = None
    has_credentials: bool
    last_seen_at: datetime | None = None
    last_state_on: bool | None = None
    last_power_w: float | None = None
    last_state_at: datetime | None = None
    created_at: datetime
    #: Shown by the UI next to the device.
    notice: str


class DeviceProvisionOut(CamelModel):
    token: str
    expires_at: datetime


class DeviceClaimRequest(CamelModel):
    token: Annotated[str, Field(min_length=20, max_length=200)]


class DeviceCommandRequest(CamelModel):
    state: bool
    duration_seconds: Annotated[int | None, Field(ge=1, le=3600)] = None


class DeviceCommandOut(CamelModel):
    id: str
    command_id: str
    device_id: str
    desired_state: bool
    duration_s: int | None = None
    status: CommandStatus
    attempts: int
    expires_at: datetime
    event_id: str | None = None
    acked_at: datetime | None = None
    error: str | None = None
    created_at: datetime


class DeviceTestOut(CamelModel):
    ok: bool
    error: str | None = None
    command: DeviceCommandOut | None = None


class DeviceStateOut(CamelModel):
    id: str
    reported_state: bool | None = None
    online: bool
    power_w: float | None = None
    at: datetime


# Resolve the forward references declared above.
SourceDetailOut.model_rebuild()
DeliveryOut.model_rebuild()


# ---------------------------------------------------------------- connectors


class ConnectorCreate(CamelModel):
    name: Annotated[str, Field(min_length=1, max_length=120)]


class DeviceKeyRotateIn(CamelModel):
    #: ``hmac`` replaces the shared key, ``ed25519`` installs or replaces the platform public key.
    kind: Literal["hmac", "ed25519"]


class DeviceKeyRotateOut(CamelModel):
    command_id: str
    kind: str
    kid: str


class DeviceKeyStatusOut(CamelModel):
    """Key ids and rotation state of a device. No key material."""

    command_alg: str
    command_key_id: str | None
    retired_command_key_ids: list[str]
    signing_key_id: str | None
    key_version: int
    rotation_pending: bool
    pending_signing_key_id: str | None
    pending_command_key_id: str | None
    previous_signing_key_id: str | None
    previous_key_expires_at: datetime | None


class DeviceKeyRotatedOut(CamelModel):
    """The new key is shown once. The previous key keeps verifying reports until the expiry."""

    device_id: str
    key_version: int
    signing_key: str
    previous_key_expires_at: datetime


class ConnectorOut(CamelModel):
    """No credential material. ``online`` is derived from the last heartbeat."""

    id: str
    name: str
    status: ConnectorStatus
    online: bool
    version: str | None
    queue_depth: int
    capabilities: list[str]
    last_heartbeat_at: datetime | None
    claimed_at: datetime | None
    created_at: datetime


class ConnectorCreatedOut(CamelModel):
    """The registration token is shown once and expires."""

    connector: ConnectorOut
    token: str
    expires_at: datetime


class ConnectorClaimRequest(CamelModel):
    token: Annotated[str, Field(min_length=20, max_length=200)]


# ---------------------------------------------------------------- rules engine


class ArmingOut(CamelModel):
    mode: ArmingMode
    changed_at: datetime
    changed_by_source: ArmingSource
    changed_by_id: str | None = None


class ArmingSet(CamelModel):
    mode: ArmingMode


class ArmingScheduleCreate(CamelModel):
    name: Annotated[str, Field(min_length=1, max_length=120)]
    mode: ArmingMode
    schedule: Schedule
    enabled: bool = True


class ArmingScheduleUpdate(CamelModel):
    name: Annotated[str | None, Field(min_length=1, max_length=120)] = None
    mode: ArmingMode | None = None
    schedule: Schedule | None = None
    enabled: bool | None = None


class ArmingScheduleOut(CamelModel):
    id: str
    name: str
    mode: ArmingMode
    schedule: dict[str, Any]
    enabled: bool
    created_at: datetime


class SensorOut(CamelModel):
    id: str
    device_id: str
    name: str
    kind: SensorKind
    active: bool
    last_changed_at: datetime | None = None
    last_active_at: datetime | None = None
    last_seen_at: datetime | None = None
    arming_mode_on_active: ArmingMode | None = None


class SensorUpdate(CamelModel):
    #: Null clears it. Presence in the payload decides, so clearing is possible.
    arming_mode_on_active: ArmingMode | None = None


class SensorHistoryOut(CamelModel):
    id: str
    active: bool
    at: datetime


class RuleCreate(CamelModel):
    name: Annotated[str, Field(min_length=1, max_length=120)]
    expression: Annotated[str, Field(min_length=1, max_length=500)]
    enabled: bool = True
    trigger_id: str | None = None
    #: Standalone rules only. The trigger whose actions run when the rule fires.
    action_trigger_id: str | None = None
    modes: Annotated[list[ArmingMode], Field(min_length=1, max_length=3)] = Field(
        default_factory=lambda: list(ArmingMode)
    )
    schedule: Schedule | None = None
    confidence_boost: Annotated[float, Field(ge=0, le=0.3)] = 0.0
    cooldown_seconds: Annotated[int, Field(ge=0, le=86400)] = 60


class RuleUpdate(CamelModel):
    name: Annotated[str | None, Field(min_length=1, max_length=120)] = None
    expression: Annotated[str | None, Field(min_length=1, max_length=500)] = None
    enabled: bool | None = None
    trigger_id: str | None = None
    action_trigger_id: str | None = None
    modes: Annotated[list[ArmingMode] | None, Field(min_length=1, max_length=3)] = None
    schedule: Schedule | None = None
    confidence_boost: Annotated[float | None, Field(ge=0, le=0.3)] = None
    cooldown_seconds: Annotated[int | None, Field(ge=0, le=86400)] = None


class RuleOut(CamelModel):
    id: str
    name: str
    expression: str
    enabled: bool
    trigger_id: str | None = None
    action_trigger_id: str | None = None
    modes: list[ArmingMode]
    schedule: dict[str, Any] | None = None
    confidence_boost: float
    cooldown_seconds: int
    last_fired_at: datetime | None = None
    created_at: datetime


class RuleValidateRequest(CamelModel):
    expression: Annotated[str, Field(max_length=2000)]


class RuleValidateOut(CamelModel):
    valid: bool
    error: str | None = None
    window_seconds: int = 0


class RuleFiringOut(CamelModel):
    id: str
    rule_id: str
    fired_at: datetime
    arming_mode: str
