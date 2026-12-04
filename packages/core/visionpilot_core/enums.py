"""Domain enumerations.

One definition serving three consumers: the SQLAlchemy column types, the Pydantic
API schemas, and the worker logic. Under the previous TypeScript/Python split these
existed three times — as a Prisma enum, a Zod union, and a Pydantic ``Literal`` — and
keeping them aligned needed a dedicated test suite.

All inherit ``str`` so they serialise to their value in JSON and compare cleanly
against database rows without explicit conversion.
"""

from __future__ import annotations

from enum import Enum


class UserRole(str, Enum):
    OWNER = "OWNER"
    ADMIN = "ADMIN"
    MEMBER = "MEMBER"

    @property
    def implied(self) -> frozenset[str]:
        """Roles this one satisfies.

        OWNER subsumes ADMIN, which subsumes MEMBER. Encoded here rather than at each
        call site so a route guarded on ADMIN does not have to remember to also list
        OWNER — the mistake that eventually locks an owner out of their own account.
        """
        if self is UserRole.OWNER:
            return frozenset({"OWNER", "ADMIN", "MEMBER"})
        if self is UserRole.ADMIN:
            return frozenset({"ADMIN", "MEMBER"})
        return frozenset({"MEMBER"})


class PlatformRole(str, Enum):
    """Platform-staff capability, deliberately separate from tenant role.

    A customer's ADMIN must never reach model bindings, so this cannot be folded into
    UserRole.
    """

    NONE = "NONE"
    PLATFORM_ADMIN = "PLATFORM_ADMIN"
    #: Read-only access to the admin console, to help customers. No writes.
    SUPPORT = "SUPPORT"
    #: Billing admin: plans, quotas, usage and billing events. Read-only elsewhere.
    BILLING = "BILLING"


class SourceKind(str, Enum):
    #: Cloud worker dials a reachable RTSP/RTSPS URL.
    RTSP_DIRECT = "RTSP_DIRECT"
    #: On-premise relay container. No local inference.
    CONNECTOR = "CONNECTOR"
    #: Relay plus local Stage 0/1 (phase 2).
    EDGE_AGENT = "EDGE_AGENT"
    #: Phone or laptop camera published over WebRTC (WHIP) to MediaMTX, which republishes it as
    #: an internal RTSP stream so the ingest path is unchanged.
    BROWSER_CAMERA = "BROWSER_CAMERA"
    #: IP camera serving multipart MJPEG over http(s).
    HTTP_MJPEG = "HTTP_MJPEG"
    #: IP camera or gateway serving an HLS playlist over http(s).
    HLS = "HLS"


class SourceStatus(str, Enum):
    PENDING = "PENDING"
    CONNECTING = "CONNECTING"
    ONLINE = "ONLINE"
    OFFLINE = "OFFLINE"
    ERROR = "ERROR"
    DISABLED = "DISABLED"


class Capability(str, Enum):
    """What a preset needs, independent of which model provides it."""

    OBJECT_DETECTION = "OBJECT_DETECTION"
    POSE_ESTIMATION = "POSE_ESTIMATION"
    VISION_LANGUAGE = "VISION_LANGUAGE"


class ModelProvider(str, Enum):
    INTERNAL_YOLO = "INTERNAL_YOLO"
    INTERNAL_POSE = "INTERNAL_POSE"
    VLM_ANTHROPIC = "VLM_ANTHROPIC"
    VLM_OPENAI = "VLM_OPENAI"
    VLM_GOOGLE = "VLM_GOOGLE"


class PipelineStage(str, Enum):
    STAGE_0_MOTION = "STAGE_0_MOTION"
    STAGE_1_DETECT = "STAGE_1_DETECT"
    STAGE_2_SPECIALIST = "STAGE_2_SPECIALIST"
    STAGE_3_VLM = "STAGE_3_VLM"


class EventStatus(str, Enum):
    #: Passed an early stage, still being evaluated.
    CANDIDATE = "CANDIDATE"
    #: Met threshold; actions dispatched.
    CONFIRMED = "CONFIRMED"
    #: Real match, but inside a cooldown window.
    SUPPRESSED = "SUPPRESSED"
    #: User rejected it.
    DISMISSED = "DISMISSED"


class MediaKind(str, Enum):
    FRAME = "FRAME"
    THUMBNAIL = "THUMBNAIL"
    CLIP = "CLIP"


class MediaStatus(str, Enum):
    PENDING = "PENDING"
    READY = "READY"
    FAILED = "FAILED"


class TokenPurpose(str, Enum):
    """What a single-use account token authorises. A token is valid for one purpose only."""

    INVITE = "INVITE"
    PASSWORD_RESET = "PASSWORD_RESET"
    EMAIL_VERIFY = "EMAIL_VERIFY"


class ActionType(str, Enum):
    EMAIL = "EMAIL"
    SMS = "SMS"
    VOICE = "VOICE"
    PUSH = "PUSH"
    WEBHOOK = "WEBHOOK"
    RELAY = "RELAY"


class ActionTier(str, Enum):
    """Consequence tier. Gates whether the orchestrator may act without a human.

    The ordering is meaningful: anything above NOTIFY touches the physical world.
    """

    #: Messages. Fires automatically.
    NOTIFY = "NOTIFY"
    #: Relays, sirens, gates. Fires automatically, with fail-safe defaults.
    PHYSICAL = "PHYSICAL"
    #: Hard to reverse. Requires in-app human confirmation, always audited.
    HIGH_CONSEQUENCE = "HIGH_CONSEQUENCE"


class DeliveryStatus(str, Enum):
    PENDING = "PENDING"
    #: HIGH_CONSEQUENCE tier, blocked on a human.
    AWAITING_CONFIRMATION = "AWAITING_CONFIRMATION"
    SENT = "SENT"
    DELIVERED = "DELIVERED"
    #: A recipient explicitly acknowledged.
    ACKED = "ACKED"
    FAILED = "FAILED"
    #: Cooldown or dedup swallowed it.
    SUPPRESSED = "SUPPRESSED"
    CANCELLED = "CANCELLED"


class FeedbackVerdict(str, Enum):
    TRUE_POSITIVE = "TRUE_POSITIVE"
    FALSE_POSITIVE = "FALSE_POSITIVE"
    UNSURE = "UNSURE"


class DeviceTransport(str, Enum):
    MQTT = "MQTT"
    HTTP = "HTTP"
    #: Reachable only via an on-premise connector, never from cloud.
    BLUETOOTH = "BLUETOOTH"


class ConnectorStatus(str, Enum):
    """Lifecycle of an on-site connector. Online or offline is derived from the last heartbeat."""

    #: Registered by an admin, one-time token not yet exchanged.
    PENDING = "PENDING"
    ACTIVE = "ACTIVE"
    #: Credential wiped. Terminal: register a new connector instead of reviving this one.
    REVOKED = "REVOKED"


class DeviceStatus(str, Enum):
    UNPROVISIONED = "UNPROVISIONED"
    ONLINE = "ONLINE"
    OFFLINE = "OFFLINE"
    ERROR = "ERROR"
    #: Credentials wiped. Terminal: a revoked device is re-registered, never revived.
    REVOKED = "REVOKED"


class DeviceKind(str, Enum):
    """What is on the other end. Decides the trust tier and which adapter drives it."""

    #: Our own ESP32 relay board, dry contact only, signed MQTT protocol.
    RELAY = "RELAY"
    SHELLY = "SHELLY"
    TASMOTA = "TASMOTA"
    HOME_ASSISTANT = "HOME_ASSISTANT"
    WEBHOOK = "WEBHOOK"

    @property
    def is_third_party(self) -> bool:
        return self is not DeviceKind.RELAY


class CommandStatus(str, Enum):
    PENDING = "PENDING"
    SENT = "SENT"
    ACKED = "ACKED"
    FAILED = "FAILED"
    EXPIRED = "EXPIRED"


class PresetCategory(str, Enum):
    INTRUSION = "INTRUSION"
    SAFETY = "SAFETY"
    OPERATIONS = "OPERATIONS"
    ASSET = "ASSET"


class ZoneRequirement(str, Enum):
    REQUIRED = "REQUIRED"
    OPTIONAL = "OPTIONAL"
    UNUSED = "UNUSED"


class ArmingMode(str, Enum):
    """Site arming mode. Each rule declares the modes it is active in."""

    HOME = "HOME"
    AWAY = "AWAY"
    NIGHT = "NIGHT"


class ArmingSource(str, Enum):
    """What changed the arming mode. Recorded on every change."""

    APP = "APP"
    SCHEDULE = "SCHEDULE"
    DEVICE = "DEVICE"


class SensorKind(str, Enum):
    """Kind of sensor input reported through the device gateway."""

    CONTACT = "CONTACT"
    MOTION = "MOTION"
    SMOKE = "SMOKE"


class AlertSeverity(str, Enum):
    """How urgent a system alert or event is. Drives channel choice and quiet hours."""

    INFO = "INFO"
    WARNING = "WARNING"
    CRITICAL = "CRITICAL"


class NotificationChannel(str, Enum):
    EMAIL = "EMAIL"
    SMS = "SMS"
    VOICE = "VOICE"
    PUSH = "PUSH"


class PageStatus(str, Enum):
    """On-call page lifecycle. OPEN pages escalate until acknowledged or out of people."""

    OPEN = "OPEN"
    ACKED = "ACKED"
    #: Nobody left to escalate to. Org admins were notified as the last resort.
    EXHAUSTED = "EXHAUSTED"


class HeldStatus(str, Enum):
    HELD = "HELD"
    SENT = "SENT"
    DROPPED = "DROPPED"


class CameraAlertKind(str, Enum):
    OFFLINE = "OFFLINE"
    RECOVERED = "RECOVERED"
    BLOCKED_LENS = "BLOCKED_LENS"
    MOVED = "MOVED"
    TAMPER_CLEARED = "TAMPER_CLEARED"
