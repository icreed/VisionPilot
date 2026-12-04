"""SQLAlchemy models.

Conventions, each load-bearing:

- Every tenant-owned row carries ``org_id`` and is indexed on it. Tenant scoping goes in the
  WHERE clause of every query, never as a check after the fetch, so it cannot be forgotten
  on a later code path.
- Enums are stored as VARCHAR with a CHECK constraint (``native_enum=False``) rather than as
  Postgres enum types. Adding a value to a native enum cannot run inside a transaction with
  other DDL, which makes routine migrations awkward for a product that will keep gaining
  action types and statuses.
- JSON columns use JSONB on Postgres and plain JSON elsewhere, so the test suite can run on
  SQLite without a container.
- Camera credentials are encrypted at rest and never selected into an API response.
"""

from __future__ import annotations

import secrets
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    mapped_column,
    relationship,
)
from visionpilot_core.enums import (
    ActionTier,
    ActionType,
    AlertSeverity,
    ArmingMode,
    ArmingSource,
    CameraAlertKind,
    Capability,
    CommandStatus,
    ConnectorStatus,
    DeliveryStatus,
    DeviceKind,
    DeviceStatus,
    DeviceTransport,
    EventStatus,
    FeedbackVerdict,
    HeldStatus,
    MediaKind,
    MediaStatus,
    ModelProvider,
    NotificationChannel,
    PageStatus,
    PipelineStage,
    PlatformRole,
    SensorKind,
    SourceKind,
    SourceStatus,
    TokenPurpose,
    UserRole,
)


def make_id(prefix: str) -> str:
    """Prefixed, collision-resistant identifier.

    The prefix costs nothing and pays for itself the first time a support ticket quotes an
    id — ``evt_9f2a…`` is immediately recognisable as an event, where a bare UUID is not.
    80 bits of entropy from ``token_hex(10)``.
    """
    return f"{prefix}_{secrets.token_hex(10)}"


def _id_column(prefix: str) -> Mapped[str]:
    return mapped_column(
        sa.String(32),
        primary_key=True,
        default=lambda: make_id(prefix),
    )


def _enum(enum_cls: type, name: str) -> sa.Enum:
    return sa.Enum(
        enum_cls,
        name=name,
        native_enum=False,
        # Store the value, not the Python member name. They coincide today, but relying on
        # that would break silently the moment someone renames a member.
        values_callable=lambda e: [m.value for m in e],
        length=32,
    )


#: JSONB where available; plain JSON keeps SQLite-backed tests working.
JSON_TYPE = sa.JSON().with_variant(JSONB, "postgresql")


def _now() -> datetime:
    from datetime import UTC

    return datetime.now(UTC)


class Base(DeclarativeBase):
    type_annotation_map = {dict[str, Any]: JSON_TYPE, list[Any]: JSON_TYPE}


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=_now, onupdate=_now, nullable=False
    )


# ============================================================ tenancy & identity


class Organization(Base, TimestampMixin):
    __tablename__ = "organizations"

    id: Mapped[str] = _id_column("org")
    name: Mapped[str] = mapped_column(sa.String(200), nullable=False)
    slug: Mapped[str] = mapped_column(sa.String(80), unique=True, nullable=False)

    # Retention is a tenant-level compliance control: a tenant promising 30-day retention
    # must actually stop holding video on day 31.
    media_retention_days: Mapped[int] = mapped_column(default=30, nullable=False)
    event_retention_days: Mapped[int] = mapped_column(default=365, nullable=False)

    #: Soft cap so one runaway tenant cannot consume the whole GPU fleet.
    max_cameras: Mapped[int] = mapped_column(default=10, nullable=False)
    timezone: Mapped[str] = mapped_column(sa.String(64), default="UTC", nullable=False)
    #: Commercial plan id. Only used as a feature-flag scope until billing exists.
    plan: Mapped[str] = mapped_column(sa.String(32), default="free", nullable=False)
    #: Platform-set AI controls (X-15). ``ai_disabled`` stops embedding, search, NL drafts and
    #: evaluation runs for the org. ``ai_spend_cap_micros`` is a monthly ceiling on AI cost in
    #: millionths of a US dollar, NULL for no cap.
    ai_disabled: Mapped[bool] = mapped_column(
        sa.Boolean, default=False, server_default=sa.false(), nullable=False
    )
    ai_spend_cap_micros: Mapped[int | None] = mapped_column(sa.BigInteger)

    users: Mapped[list[User]] = relationship(back_populates="org", cascade="all, delete-orphan")
    sources: Mapped[list[CameraSource]] = relationship(
        back_populates="org", cascade="all, delete-orphan"
    )
    triggers: Mapped[list[Trigger]] = relationship(
        back_populates="org", cascade="all, delete-orphan"
    )
    events: Mapped[list[Event]] = relationship(back_populates="org", cascade="all, delete-orphan")
    devices: Mapped[list[Device]] = relationship(back_populates="org", cascade="all, delete-orphan")
    api_keys: Mapped[list[ApiKey]] = relationship(
        back_populates="org", cascade="all, delete-orphan"
    )


class User(Base, TimestampMixin):
    __tablename__ = "users"
    __table_args__ = (
        sa.Index("ix_users_org", "org_id"),
        sa.Index("ix_users_created_id", "created_at", "id"),
        # Delivery gating resolves an SMS or voice target to a user by (org, phone).
        sa.Index("ix_users_org_phone", "org_id", "phone_e164"),
    )

    id: Mapped[str] = _id_column("usr")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    email: Mapped[str] = mapped_column(sa.String(320), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    name: Mapped[str | None] = mapped_column(sa.String(200))

    role: Mapped[UserRole] = mapped_column(
        _enum(UserRole, "user_role"), default=UserRole.MEMBER, nullable=False
    )
    #: Platform-staff capability, deliberately separate so a tenant ADMIN can never reach
    #: model bindings.
    platform_role: Mapped[PlatformRole] = mapped_column(
        _enum(PlatformRole, "platform_role"),
        default=PlatformRole.NONE,
        nullable=False,
    )

    phone_e164: Mapped[str | None] = mapped_column(sa.String(20))
    is_active: Mapped[bool] = mapped_column(default=True, nullable=False)
    last_login_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))

    #: Admin suspension. Distinct from ``is_active`` (account closed): reversible, carries a
    #: reason, blocks login and API use and revokes sessions, but keeps all data.
    is_suspended: Mapped[bool] = mapped_column(
        default=False, server_default=sa.false(), nullable=False
    )
    suspended_reason: Mapped[str | None] = mapped_column(sa.String(500))
    suspended_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))

    #: Login lockout state. Consecutive failures extend ``locked_until`` with exponential backoff.
    failed_login_count: Mapped[int] = mapped_column(default=0, server_default="0", nullable=False)
    locked_until: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))

    #: Set when the owner of the mailbox proves control (verification link, invite accept, or a
    #: completed password reset). Unverified accounts cannot create actions that send messages.
    email_verified_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))

    #: TOTP secret, AES-GCM encrypted. Present from enrolment start; 2FA is active only once
    #: ``totp_enabled_at`` is set by a confirming code.
    totp_secret_encrypted: Mapped[str | None] = mapped_column(sa.String(255))
    totp_enabled_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    #: Last accepted 30 second time step, so a code cannot be replayed within its window.
    totp_last_step: Mapped[int | None] = mapped_column(sa.BigInteger)

    org: Mapped[Organization] = relationship(back_populates="users")
    refresh_tokens: Mapped[list[RefreshToken]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    feedback: Mapped[list[Feedback]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )


class OneTimeToken(Base):
    """Single-use account token (invite, password reset, email verification), stored hashed.

    The raw token exists only in the email. Consuming it is one conditional UPDATE on
    ``used_at IS NULL AND expires_at > now``, so two concurrent submissions cannot both win.
    Invites carry the target ``org_id``, ``role`` and ``email``; the other purposes carry
    ``user_id``.
    """

    __tablename__ = "one_time_tokens"
    __table_args__ = (
        sa.Index("ix_ott_user_purpose", "user_id", "purpose"),
        sa.Index("ix_ott_org_created", "org_id", "created_at", "id"),
        sa.Index("ix_ott_expires", "expires_at"),
    )

    id: Mapped[str] = _id_column("ott")
    purpose: Mapped[TokenPurpose] = mapped_column(
        _enum(TokenPurpose, "token_purpose"), nullable=False
    )
    token_hash: Mapped[str] = mapped_column(sa.String(64), unique=True, nullable=False)
    user_id: Mapped[str | None] = mapped_column(sa.ForeignKey("users.id", ondelete="CASCADE"))
    org_id: Mapped[str | None] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE")
    )
    #: Invite target address, lower case.
    email: Mapped[str | None] = mapped_column(sa.String(320))
    #: Invite role.
    role: Mapped[UserRole | None] = mapped_column(_enum(UserRole, "user_role"))
    created_by: Mapped[str | None] = mapped_column(sa.String(32))
    expires_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=_now, nullable=False
    )


class RecoveryCode(Base):
    """Two-factor recovery code, stored as a SHA-256 hash and spent at most once."""

    __tablename__ = "recovery_codes"
    __table_args__ = (sa.Index("ix_recovery_codes_user", "user_id"),)

    id: Mapped[str] = _id_column("rec")
    user_id: Mapped[str] = mapped_column(
        sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    code_hash: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=_now, nullable=False
    )


class RefreshToken(Base):
    """Opaque rotating refresh tokens, stored hashed.

    Not JWTs: refresh tokens need server-side revocation, which a stateless signed token
    cannot give us. Rotated on every use, so a stolen token is single-use and its reuse is
    detectable.
    """

    __tablename__ = "refresh_tokens"
    __table_args__ = (sa.Index("ix_refresh_tokens_user", "user_id"),)

    id: Mapped[str] = _id_column("rft")
    user_id: Mapped[str] = mapped_column(
        sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    token_hash: Mapped[str] = mapped_column(sa.String(64), unique=True, nullable=False)
    #: Shared by every token descended from one login. Presenting an already-rotated token
    #: revokes the whole family. NULL on rows from before the column existed.
    family_id: Mapped[str | None] = mapped_column(sa.String(32), index=True)
    expires_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    user_agent: Mapped[str | None] = mapped_column(sa.String(400))
    ip: Mapped[str | None] = mapped_column(sa.String(64))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=_now, nullable=False
    )

    user: Mapped[User] = relationship(back_populates="refresh_tokens")


class ApiKey(Base):
    """Bearer credential used by on-premise connectors to register and stream."""

    __tablename__ = "api_keys"
    __table_args__ = (sa.Index("ix_api_keys_org", "org_id"),)

    id: Mapped[str] = _id_column("key")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(sa.String(120), nullable=False)
    key_hash: Mapped[str] = mapped_column(sa.String(64), unique=True, nullable=False)
    #: Shown in the UI so a key can be identified without revealing it.
    key_prefix: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=_now, nullable=False
    )

    org: Mapped[Organization] = relationship(back_populates="api_keys")


# ============================================================ camera sources

#: Triggers reference zones many-to-many. A plain association table is enough — there is no
#: per-link data worth modelling.
trigger_zones = sa.Table(
    "trigger_zones",
    Base.metadata,
    sa.Column(
        "trigger_id",
        sa.ForeignKey("triggers.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    sa.Column("zone_id", sa.ForeignKey("zones.id", ondelete="CASCADE"), primary_key=True),
)


class CameraSource(Base, TimestampMixin):
    __tablename__ = "camera_sources"
    __table_args__ = (
        sa.Index("ix_camera_sources_org", "org_id"),
        sa.Index("ix_camera_sources_status", "status"),
        sa.Index("ix_camera_sources_org_created_id", "org_id", "created_at", "id"),
        # The offline sweep scans on this every minute across every tenant.
        sa.Index("ix_camera_sources_liveness", "offline_alerted_at", "last_frame_at"),
    )

    id: Mapped[str] = _id_column("src")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(sa.String(120), nullable=False)
    location: Mapped[str | None] = mapped_column(sa.String(200))
    kind: Mapped[SourceKind] = mapped_column(
        _enum(SourceKind, "source_kind"), default=SourceKind.RTSP_DIRECT, nullable=False
    )
    status: Mapped[SourceStatus] = mapped_column(
        _enum(SourceStatus, "source_status"),
        default=SourceStatus.PENDING,
        nullable=False,
    )

    #: AES-256-GCM payload holding the full RTSP URL including any inline credentials.
    #: Never serialised into an API response.
    encrypted_url: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: Safe-to-display form with userinfo stripped.
    redacted_url: Mapped[str] = mapped_column(sa.String(500), nullable=False)

    # Discovered on first successful connect.
    width: Mapped[int | None]
    height: Mapped[int | None]
    source_fps: Mapped[float | None]
    codec: Mapped[str | None] = mapped_column(sa.String(32))

    # Per-source overrides of the global sampling defaults.
    sample_fps: Mapped[float] = mapped_column(default=3.0, nullable=False)
    burst_fps: Mapped[float] = mapped_column(default=10.0, nullable=False)

    timezone: Mapped[str] = mapped_column(sa.String(64), default="UTC", nullable=False)

    # BROWSER_CAMERA publish credential. Only the hash is stored; the token is shown once.
    publish_token_hash: Mapped[str | None] = mapped_column(sa.String(64))
    publish_token_expires_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    publish_token_used_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    publish_token_used_ip: Mapped[str | None] = mapped_column(sa.String(64))
    last_frame_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    #: CONNECTOR sources only: the on-site connector that pulls this camera from the LAN.
    connector_id: Mapped[str | None] = mapped_column(
        sa.ForeignKey("connectors.id", ondelete="SET NULL"), index=True
    )
    last_error_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    last_error_text: Mapped[str | None] = mapped_column(sa.String(500))
    #: Consecutive connect failures; drives backoff and the OFFLINE transition.
    failure_count: Mapped[int] = mapped_column(default=0, nullable=False)
    #: Set when an offline alert was raised, cleared when frames return. Keeps the sweep from
    #: alerting every minute for the same outage.
    offline_alerted_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    #: Per-camera media retention in days. Null uses the organisation default.
    retention_days: Mapped[int | None]
    #: Tamper kinds currently reported by ingest and already alerted (BLOCKED_LENS, MOVED).
    tamper_active: Mapped[list[Any]] = mapped_column(
        JSON_TYPE, default=list, server_default="[]", nullable=False
    )

    org: Mapped[Organization] = relationship(back_populates="sources")
    zones: Mapped[list[Zone]] = relationship(back_populates="source", cascade="all, delete-orphan")
    triggers: Mapped[list[Trigger]] = relationship(
        back_populates="source", cascade="all, delete-orphan"
    )
    events: Mapped[list[Event]] = relationship(
        back_populates="source", cascade="all, delete-orphan"
    )


class Connector(Base, TimestampMixin):
    """An on-site connector (phase 3). Outbound only: it claims, then heartbeats."""

    __tablename__ = "connectors"
    __table_args__ = (sa.Index("ix_connectors_org_created_id", "org_id", "created_at", "id"),)

    id: Mapped[str] = _id_column("con")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(sa.String(120), nullable=False)
    status: Mapped[ConnectorStatus] = mapped_column(
        _enum(ConnectorStatus, "connector_status"),
        default=ConnectorStatus.PENDING,
        nullable=False,
    )
    #: Only the hash of the one-time registration token is stored.
    registration_token_hash: Mapped[str | None] = mapped_column(
        sa.String(64), unique=True, index=True
    )
    registration_expires_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    #: Per-connector HMAC key, AES-GCM encrypted. Wiped on revoke.
    signing_key_encrypted: Mapped[str | None] = mapped_column(sa.String(400))
    claimed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))

    last_heartbeat_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    #: Timestamp of the newest accepted heartbeat. A heartbeat must be newer, so a captured
    #: one cannot be replayed.
    last_heartbeat_ts: Mapped[int] = mapped_column(
        sa.BigInteger, default=0, server_default="0", nullable=False
    )
    version: Mapped[str | None] = mapped_column(sa.String(40))
    queue_depth: Mapped[int] = mapped_column(default=0, server_default="0", nullable=False)
    capabilities: Mapped[list[Any]] = mapped_column(JSON_TYPE, default=list, nullable=False)
    #: Newest accepted timestamp per signed endpoint. Each must be strictly newer, so a captured
    #: request cannot be replayed. Separate counters keep concurrent endpoints from colliding.
    last_poll_ts: Mapped[int] = mapped_column(
        sa.BigInteger, default=0, server_default="0", nullable=False
    )
    last_keys_ts: Mapped[int] = mapped_column(
        sa.BigInteger, default=0, server_default="0", nullable=False
    )
    last_state_ts: Mapped[int] = mapped_column(
        sa.BigInteger, default=0, server_default="0", nullable=False
    )
    last_discovery_poll_ts: Mapped[int] = mapped_column(
        sa.BigInteger, default=0, server_default="0", nullable=False
    )
    last_discovery_ts: Mapped[int] = mapped_column(
        sa.BigInteger, default=0, server_default="0", nullable=False
    )


class ConnectorCommand(Base, TimestampMixin):
    """A signed device command waiting for a connector to pick it up (outbound polling).

    Delivered at most once: the poll marks it delivered before returning it, so a command is
    never replayed to the site. Expired commands are never returned.
    """

    __tablename__ = "connector_commands"
    __table_args__ = (
        sa.Index("ix_connector_commands_pending", "connector_id", "delivered_at", "created_at"),
    )

    id: Mapped[str] = _id_column("ccm")
    connector_id: Mapped[str] = mapped_column(
        sa.ForeignKey("connectors.id", ondelete="CASCADE"), nullable=False
    )
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    device_id: Mapped[str] = mapped_column(
        sa.ForeignKey("devices.id", ondelete="CASCADE"), nullable=False
    )
    command_id: Mapped[str] = mapped_column(sa.String(64), unique=True, nullable=False)
    #: The device command envelope, already signed with the device key.
    payload: Mapped[str] = mapped_column(sa.Text, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    delivered_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))


class Zone(Base, TimestampMixin):
    """Polygon region within a source's frame.

    Coordinates are normalised 0..1, so a zone survives someone swapping the camera for a
    higher-resolution one — pixel coordinates would silently point at the wrong part of the
    scene.
    """

    __tablename__ = "zones"
    __table_args__ = (sa.Index("ix_zones_source", "source_id"),)

    id: Mapped[str] = _id_column("zone")
    source_id: Mapped[str] = mapped_column(
        sa.ForeignKey("camera_sources.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(sa.String(80), nullable=False)
    #: ``[{"x": 0.12, "y": 0.44}, ...]`` — minimum 3 points, enforced in the API schema.
    polygon: Mapped[list[Any]] = mapped_column(JSON_TYPE, nullable=False)
    color: Mapped[str] = mapped_column(sa.String(9), default="#2563eb", nullable=False)

    source: Mapped[CameraSource] = relationship(back_populates="zones")
    triggers: Mapped[list[Trigger]] = relationship(secondary=trigger_zones, back_populates="zones")


# ============================================================ triggers


class Trigger(Base, TimestampMixin):
    __tablename__ = "triggers"
    __table_args__ = (
        sa.Index("ix_triggers_org", "org_id"),
        sa.Index("ix_triggers_org_created_id", "org_id", "created_at", "id"),
        sa.Index("ix_triggers_source_enabled", "source_id", "enabled"),
    )

    id: Mapped[str] = _id_column("trg")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    source_id: Mapped[str] = mapped_column(
        sa.ForeignKey("camera_sources.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(sa.String(120), nullable=False)
    enabled: Mapped[bool] = mapped_column(default=True, nullable=False)

    #: Registry key from ``visionpilot_core.presets``. Never renamed once shipped.
    preset_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)

    #: The "Add Context" box. Capped in the API schema because it is interpolated into a
    #: vision-language prompt. Ignored when the bound preset has supports_context = False.
    context_prompt: Mapped[str | None] = mapped_column(sa.Text)

    #: Preset-specific settings, validated against the preset's config model.
    config: Mapped[dict[str, Any]] = mapped_column(JSON_TYPE, default=dict, nullable=False)

    #: Minimum confidence to promote a candidate to CONFIRMED.
    confidence_threshold: Mapped[float] = mapped_column(default=0.6, nullable=False)

    #: Suppression window after a confirmed event. The single most important defence
    #: against alert storms — without it one loiterer generates hundreds of messages.
    cooldown_seconds: Mapped[int] = mapped_column(default=180, nullable=False)

    #: Active window. Null means always active.
    schedule: Mapped[dict[str, Any] | None] = mapped_column(JSON_TYPE)

    org: Mapped[Organization] = relationship(back_populates="triggers")
    source: Mapped[CameraSource] = relationship(back_populates="triggers")
    zones: Mapped[list[Zone]] = relationship(secondary=trigger_zones, back_populates="triggers")
    actions: Mapped[list[TriggerAction]] = relationship(
        back_populates="trigger",
        cascade="all, delete-orphan",
        order_by="TriggerAction.position",
    )
    events: Mapped[list[Event]] = relationship(
        back_populates="trigger", cascade="all, delete-orphan"
    )


class TriggerAction(Base, TimestampMixin):
    __tablename__ = "trigger_actions"
    __table_args__ = (sa.Index("ix_trigger_actions_trigger_pos", "trigger_id", "position"),)

    id: Mapped[str] = _id_column("act")
    trigger_id: Mapped[str] = mapped_column(
        sa.ForeignKey("triggers.id", ondelete="CASCADE"), nullable=False
    )
    type: Mapped[ActionType] = mapped_column(_enum(ActionType, "action_type"), nullable=False)
    #: Mirrors the handler's tier. Copied from the handler at write time, never accepted
    #: from a request — otherwise a client could downgrade a lock action to NOTIFY and skip
    #: human confirmation.
    tier: Mapped[ActionTier] = mapped_column(
        _enum(ActionTier, "action_tier"), default=ActionTier.NOTIFY, nullable=False
    )
    enabled: Mapped[bool] = mapped_column(default=True, nullable=False)
    #: Execution order within the trigger; lower runs first, and escalation walks upward.
    position: Mapped[int] = mapped_column(default=0, nullable=False)

    config: Mapped[dict[str, Any]] = mapped_column(JSON_TYPE, default=dict, nullable=False)

    include_thumbnail: Mapped[bool] = mapped_column(default=True, nullable=False)
    include_clip: Mapped[bool] = mapped_column(default=False, nullable=False)

    #: Escalate to the next action if nobody acknowledges within N seconds. Null disables.
    escalate_after_seconds: Mapped[int | None]

    trigger: Mapped[Trigger] = relationship(back_populates="actions")
    deliveries: Mapped[list[ActionDelivery]] = relationship(
        back_populates="trigger_action", cascade="all, delete-orphan"
    )


# ============================================================ events


class Event(Base, TimestampMixin):
    __tablename__ = "events"
    __table_args__ = (
        # Collapses a burst of frames of the same occurrence into one row. The unique
        # constraint is what makes the event consumer safe to run at-least-once.
        sa.UniqueConstraint("trigger_id", "dedup_key", name="uq_events_trigger_dedup"),
        sa.Index("ix_events_org_detected", "org_id", "detected_at"),
        sa.Index("ix_events_org_detected_id", "org_id", "detected_at", "id"),
        sa.Index("ix_events_source_detected", "source_id", "detected_at"),
        sa.Index("ix_events_status", "status"),
    )

    id: Mapped[str] = _id_column("evt")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    source_id: Mapped[str] = mapped_column(
        sa.ForeignKey("camera_sources.id", ondelete="CASCADE"), nullable=False
    )
    trigger_id: Mapped[str] = mapped_column(
        sa.ForeignKey("triggers.id", ondelete="CASCADE"), nullable=False
    )

    status: Mapped[EventStatus] = mapped_column(
        _enum(EventStatus, "event_status"), default=EventStatus.CANDIDATE, nullable=False
    )
    #: Deepest stage this event reached — the cascade audit trail.
    stage: Mapped[PipelineStage] = mapped_column(
        _enum(PipelineStage, "pipeline_stage"),
        default=PipelineStage.STAGE_0_MOTION,
        nullable=False,
    )

    confidence: Mapped[float] = mapped_column(nullable=False)
    #: One-line user-facing description from the preset's interpret(). Must never name the
    #: underlying model.
    summary: Mapped[str] = mapped_column(sa.String(500), nullable=False)

    #: When the frame was captured, not when we processed it. Drives clip extraction.
    captured_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    detected_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=_now, nullable=False
    )

    #: Per-stage raw output plus preset evidence. Kept for debugging, threshold tuning, and
    #: as the future fine-tuning corpus.
    detections: Mapped[dict[str, Any]] = mapped_column(JSON_TYPE, default=dict, nullable=False)

    #: Which binding produced the decisive verdict. Lets us measure model quality per preset
    #: and justify a rollback.
    model_binding_id: Mapped[str | None] = mapped_column(
        sa.ForeignKey("model_bindings.id", ondelete="SET NULL")
    )

    dedup_key: Mapped[str] = mapped_column(sa.String(64), nullable=False)

    org: Mapped[Organization] = relationship(back_populates="events")
    source: Mapped[CameraSource] = relationship(back_populates="events")
    trigger: Mapped[Trigger] = relationship(back_populates="events")
    model_binding: Mapped[ModelBinding | None] = relationship(back_populates="events")
    media: Mapped[list[EventMedia]] = relationship(
        back_populates="event", cascade="all, delete-orphan"
    )
    deliveries: Mapped[list[ActionDelivery]] = relationship(
        back_populates="event", cascade="all, delete-orphan"
    )
    feedback: Mapped[list[Feedback]] = relationship(
        back_populates="event", cascade="all, delete-orphan"
    )


class EventMedia(Base, TimestampMixin):
    __tablename__ = "event_media"
    __table_args__ = (
        sa.Index("ix_event_media_event_kind", "event_id", "kind"),
        # The retention reaper scans on this, hourly, across every tenant.
        sa.Index("ix_event_media_expires", "expires_at"),
    )

    id: Mapped[str] = _id_column("med")
    event_id: Mapped[str] = mapped_column(
        sa.ForeignKey("events.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[MediaKind] = mapped_column(_enum(MediaKind, "media_kind"), nullable=False)
    status: Mapped[MediaStatus] = mapped_column(
        _enum(MediaStatus, "media_status"), default=MediaStatus.PENDING, nullable=False
    )

    #: Object key in S3/R2. Served to clients only via a short-lived signed URL.
    storage_key: Mapped[str | None] = mapped_column(sa.String(500))
    mime_type: Mapped[str | None] = mapped_column(sa.String(64))
    size_bytes: Mapped[int | None]
    width: Mapped[int | None]
    height: Mapped[int | None]
    duration_ms: Mapped[int | None]

    #: The reaper deletes the object once past this instant.
    expires_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    fail_reason: Mapped[str | None] = mapped_column(sa.String(300))

    event: Mapped[Event] = relationship(back_populates="media")


class ConnectorDiscovery(Base, TimestampMixin):
    """One cloud-requested ONVIF scan run by a connector on the site network.

    ``pending`` until the connector polls for it, ``delivered`` while it scans, ``completed``
    once the signed results are stored, ``expired`` when nothing came back in time. Results are
    sanitised addresses only and are pruned a day after completion.
    """

    __tablename__ = "connector_discoveries"
    __table_args__ = (
        sa.Index("ix_connector_discoveries_org_created_id", "org_id", "created_at", "id"),
        sa.Index("ix_connector_discoveries_connector_status", "connector_id", "status"),
    )

    id: Mapped[str] = _id_column("cdv")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    connector_id: Mapped[str] = mapped_column(
        sa.ForeignKey("connectors.id", ondelete="CASCADE"), nullable=False
    )
    requested_by_id: Mapped[str | None] = mapped_column(
        sa.ForeignKey("users.id", ondelete="SET NULL")
    )
    status: Mapped[str] = mapped_column(
        sa.String(12), default="pending", server_default="pending", nullable=False
    )
    listen_seconds: Mapped[int] = mapped_column(default=3, server_default="3", nullable=False)
    results: Mapped[list[Any]] = mapped_column(JSON_TYPE, default=list, nullable=False)
    result_count: Mapped[int] = mapped_column(default=0, server_default="0", nullable=False)
    expires_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    delivered_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))


class ConnectorClip(Base, TimestampMixin):
    """A clip a connector uploaded, optionally linked to the event it documents.

    The row exists so retention, export and tenant deletion can find the object. ``event_id``
    is nullable and set null (not cascade) when event metadata is pruned first: the clip has
    its own ``expires_at``.
    """

    __tablename__ = "connector_clips"
    __table_args__ = (
        sa.Index("ix_connector_clips_org_created_id", "org_id", "created_at", "id"),
        sa.Index("ix_connector_clips_event", "event_id"),
        sa.Index("ix_connector_clips_expires", "expires_at"),
    )

    id: Mapped[str] = _id_column("clp")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    source_id: Mapped[str] = mapped_column(
        sa.ForeignKey("camera_sources.id", ondelete="CASCADE"), nullable=False
    )
    connector_id: Mapped[str | None] = mapped_column(
        sa.ForeignKey("connectors.id", ondelete="SET NULL")
    )
    event_id: Mapped[str | None] = mapped_column(sa.ForeignKey("events.id", ondelete="SET NULL"))
    storage_key: Mapped[str] = mapped_column(sa.String(500), nullable=False)
    sha256: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    mime_type: Mapped[str] = mapped_column(sa.String(64), default="video/mp4", nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))


# ============================================================ action delivery


class ActionDelivery(Base, TimestampMixin):
    """One row per (event, action, target).

    Fan-out to five phone numbers creates five rows, so a partial failure is visible rather
    than hidden behind one aggregate status — and each is independently retryable.
    """

    __tablename__ = "action_deliveries"
    __table_args__ = (
        sa.Index("ix_action_deliveries_event", "event_id"),
        # The retry sweep runs every 30 seconds against exactly this predicate.
        sa.Index("ix_action_deliveries_due", "status", "next_attempt_at"),
        sa.Index("ix_action_deliveries_created_id", "created_at", "id"),
    )

    id: Mapped[str] = _id_column("dlv")
    event_id: Mapped[str] = mapped_column(
        sa.ForeignKey("events.id", ondelete="CASCADE"), nullable=False
    )
    trigger_action_id: Mapped[str] = mapped_column(
        sa.ForeignKey("trigger_actions.id", ondelete="CASCADE"), nullable=False
    )

    status: Mapped[DeliveryStatus] = mapped_column(
        _enum(DeliveryStatus, "delivery_status"),
        default=DeliveryStatus.PENDING,
        nullable=False,
    )
    #: Resolved destination: email address, E.164 number, device id, URL.
    target: Mapped[str] = mapped_column(sa.String(320), nullable=False)

    #: hash(event, action, target). Unique, so a retry or a duplicated queue message can
    #: never produce a second 3am phone call.
    idempotency_key: Mapped[str] = mapped_column(sa.String(64), unique=True, nullable=False)

    attempts: Mapped[int] = mapped_column(default=0, nullable=False)
    max_attempts: Mapped[int] = mapped_column(default=4, nullable=False)
    next_attempt_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))

    provider_message_id: Mapped[str | None] = mapped_column(sa.String(200))
    error: Mapped[str | None] = mapped_column(sa.String(500))

    sent_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    delivered_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    acked_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))

    #: Populated only for HIGH_CONSEQUENCE actions. For a physical action there must always
    #: be a named person accountable.
    confirmed_by_id: Mapped[str | None] = mapped_column(
        sa.ForeignKey("users.id", ondelete="SET NULL")
    )
    confirmed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))

    event: Mapped[Event] = relationship(back_populates="deliveries")
    trigger_action: Mapped[TriggerAction] = relationship(back_populates="deliveries")
    confirmed_by: Mapped[User | None] = relationship()


# ============================================================ model routing


class ModelBinding(Base, TimestampMixin):
    """Maps a preset's required capability onto a concrete model.

    This indirection is what keeps model names off every user-facing surface, and what makes
    promoting a fine-tuned checkpoint a config change rather than a deploy.
    """

    __tablename__ = "model_bindings"
    __table_args__ = (
        sa.UniqueConstraint(
            "preset_id", "capability", "version", name="uq_model_bindings_scope_version"
        ),
        sa.Index("ix_model_bindings_capability_active", "capability", "is_active"),
    )

    id: Mapped[str] = _id_column("mbd")
    #: Null means the default binding for this capability, used when a preset has no
    #: specific override.
    preset_id: Mapped[str | None] = mapped_column(sa.String(64))
    capability: Mapped[Capability] = mapped_column(_enum(Capability, "capability"), nullable=False)

    provider: Mapped[ModelProvider] = mapped_column(
        _enum(ModelProvider, "model_provider"), nullable=False
    )
    #: Weights file, hosted model id, or fine-tuned checkpoint reference.
    model_ref: Mapped[str] = mapped_column(sa.String(200), nullable=False)
    params: Mapped[dict[str, Any]] = mapped_column(JSON_TYPE, default=dict, nullable=False)

    is_active: Mapped[bool] = mapped_column(default=True, nullable=False)
    version: Mapped[int] = mapped_column(default=1, nullable=False)
    notes: Mapped[str | None] = mapped_column(sa.String(1000))

    events: Mapped[list[Event]] = relationship(back_populates="model_binding")


# ============================================================ feedback & audit


class Feedback(Base):
    """The training corpus.

    Every correction here is a labelled example for per-preset fine-tuning. Captured from day
    one because clips age out with retention — a verdict not recorded now can never be
    recovered.
    """

    __tablename__ = "feedback"
    __table_args__ = (
        sa.UniqueConstraint("event_id", "user_id", name="uq_feedback_event_user"),
        sa.Index("ix_feedback_verdict", "verdict"),
    )

    id: Mapped[str] = _id_column("fbk")
    event_id: Mapped[str] = mapped_column(
        sa.ForeignKey("events.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[str] = mapped_column(
        sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    verdict: Mapped[FeedbackVerdict] = mapped_column(
        _enum(FeedbackVerdict, "feedback_verdict"), nullable=False
    )
    note: Mapped[str | None] = mapped_column(sa.String(1000))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=_now, nullable=False
    )

    event: Mapped[Event] = relationship(back_populates="feedback")
    user: Mapped[User] = relationship(back_populates="feedback")


class AuditLog(Base):
    """Append-only.

    Required evidence for two things: who authorised a HIGH_CONSEQUENCE action, and a tenant
    demonstrating recording-consent compliance. There is deliberately no update or delete
    path in the service layer.
    """

    __tablename__ = "audit_logs"
    __table_args__ = (
        sa.Index("ix_audit_logs_org_created", "org_id", "created_at"),
        sa.Index("ix_audit_logs_target", "target_type", "target_id"),
        sa.Index("ix_audit_logs_created_id", "created_at", "id"),
        sa.Index("ix_audit_logs_action_created", "action", "created_at"),
        sa.Index("ix_audit_logs_actor_created", "actor_id", "created_at"),
    )

    id: Mapped[str] = _id_column("aud")
    org_id: Mapped[str | None] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="SET NULL")
    )
    actor_id: Mapped[str | None] = mapped_column(sa.ForeignKey("users.id", ondelete="SET NULL"))

    #: Dotted verb, e.g. "trigger.updated", "action.confirmed".
    action: Mapped[str] = mapped_column(sa.String(80), nullable=False)
    target_type: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    target_id: Mapped[str | None] = mapped_column(sa.String(64))
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        "metadata", JSON_TYPE, default=dict, nullable=False
    )

    ip: Mapped[str | None] = mapped_column(sa.String(64))
    user_agent: Mapped[str | None] = mapped_column(sa.String(400))
    #: Id of the HTTP request that caused the row (``X-Request-ID``), NULL for background work.
    request_id: Mapped[str | None] = mapped_column(sa.String(64))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=_now, nullable=False
    )


class ImpersonationSession(Base):
    """A time-boxed, read-mostly support session acting as another user.

    The access token carries this row's id. The row is checked on every request, so ending it
    or letting it expire stops the token at once.
    """

    __tablename__ = "impersonation_sessions"
    __table_args__ = (
        sa.Index("ix_impersonation_actor_created", "actor_id", "created_at"),
        sa.Index("ix_impersonation_subject_created", "subject_id", "created_at"),
    )

    id: Mapped[str] = _id_column("imp")
    actor_id: Mapped[str] = mapped_column(
        sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    subject_id: Mapped[str] = mapped_column(
        sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    reason: Mapped[str] = mapped_column(sa.String(500), nullable=False)
    ticket: Mapped[str] = mapped_column(sa.String(100), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=_now, nullable=False
    )


@sa.event.listens_for(AuditLog, "before_update")
@sa.event.listens_for(AuditLog, "before_delete")
def _audit_log_is_append_only(*_args: Any) -> None:
    """Refuse ORM updates and deletes of audit rows.

    The only deletion path is the tenant erasure in ``services/compliance.py``, which uses a
    bulk Core statement after the retention and legal-hold checks. A database role without
    UPDATE and DELETE grants is the second layer and is a deployment step (docs/VERIFICATION.md).
    """
    raise RuntimeError("audit_logs rows are append-only")


# ============================================================ feature flags


class FeatureFlag(Base, TimestampMixin):
    """A named switch for a feature or UI component.

    ``enabled`` is the global value. Scoped overrides live in ``FeatureFlagRule``. Defaults for
    every known key live in code (``services.flags.DEFAULT_FLAGS``) so a fresh environment works
    before any admin input.
    """

    __tablename__ = "feature_flags"

    key: Mapped[str] = mapped_column(sa.String(120), primary_key=True)
    #: feature | ui_component | kill_switch | experiment
    kind: Mapped[str] = mapped_column(sa.String(24), default="feature", nullable=False)
    description: Mapped[str] = mapped_column(sa.String(500), default="", nullable=False)
    enabled: Mapped[bool] = mapped_column(default=True, nullable=False)
    #: Changing a critical flag needs an explicit confirmation from the admin.
    critical: Mapped[bool] = mapped_column(default=False, nullable=False)
    rollout_percent: Mapped[int] = mapped_column(default=100, server_default="100", nullable=False)
    updated_by: Mapped[str | None] = mapped_column(sa.String(32))

    rules: Mapped[list[FeatureFlagRule]] = relationship(
        back_populates="flag", cascade="all, delete-orphan"
    )


class FeatureFlagRule(Base, TimestampMixin):
    """A scoped override: user, org or plan."""

    __tablename__ = "feature_flag_rules"
    __table_args__ = (
        sa.UniqueConstraint("flag_key", "scope", "scope_ref", name="uq_flag_rule_scope"),
        sa.Index("ix_flag_rules_flag", "flag_key"),
    )

    id: Mapped[str] = _id_column("flr")
    flag_key: Mapped[str] = mapped_column(
        sa.ForeignKey("feature_flags.key", ondelete="CASCADE"), nullable=False
    )
    #: user | org | plan
    scope: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    scope_ref: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    enabled: Mapped[bool] = mapped_column(nullable=False)
    rollout_percent: Mapped[int] = mapped_column(default=100, server_default="100", nullable=False)
    reason: Mapped[str | None] = mapped_column(sa.String(500))
    updated_by: Mapped[str | None] = mapped_column(sa.String(32))

    flag: Mapped[FeatureFlag] = relationship(back_populates="rules")


# ============================================================ hardware (phase 2)


class Device(Base, TimestampMixin):
    """IoT targets. Modelled now so RELAY actions can reference them when built."""

    __tablename__ = "devices"
    __table_args__ = (
        sa.Index("ix_devices_org", "org_id"),
        sa.Index("ix_devices_org_created_id", "org_id", "created_at", "id"),
        sa.Index("ix_devices_status_seen", "status", "last_seen_at"),
    )

    id: Mapped[str] = _id_column("dev")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(sa.String(120), nullable=False)
    transport: Mapped[DeviceTransport] = mapped_column(
        _enum(DeviceTransport, "device_transport"), nullable=False
    )
    status: Mapped[DeviceStatus] = mapped_column(
        _enum(DeviceStatus, "device_status"),
        default=DeviceStatus.UNPROVISIONED,
        nullable=False,
    )

    #: MQTT topic, HTTP endpoint, or BLE characteristic.
    address: Mapped[str] = mapped_column(sa.String(300), nullable=False)
    config: Mapped[dict[str, Any]] = mapped_column(JSON_TYPE, default=dict, nullable=False)

    #: The state the device must assume on loss of connectivity or power. Fail-safe is
    #: mandatory for PHYSICAL and HIGH_CONSEQUENCE actions — a lock must fail UNLOCKED so
    #: fire egress is never gated on an ML inference or a network link.
    fail_safe_state: Mapped[bool] = mapped_column(default=False, nullable=False)

    #: True for anything hard to reverse. Forces human confirmation regardless of how the
    #: action itself was configured.
    requires_confirmation: Mapped[bool] = mapped_column(default=True, nullable=False)

    last_seen_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    #: Timestamp and signature of the newest accepted state report. A report older than this,
    #: or an exact copy of it, is a replay and is dropped.
    last_report_ts: Mapped[int | None] = mapped_column(sa.BigInteger)
    last_report_sig: Mapped[str | None] = mapped_column(sa.String(64))

    kind: Mapped[DeviceKind] = mapped_column(
        _enum(DeviceKind, "device_kind"),
        default=DeviceKind.RELAY,
        server_default=DeviceKind.RELAY.value,
        nullable=False,
    )
    firmware_version: Mapped[str | None] = mapped_column(sa.String(40))
    #: Own relay only: commands go through this on-site connector instead of the cloud broker.
    connector_id: Mapped[str | None] = mapped_column(
        sa.ForeignKey("connectors.id", ondelete="SET NULL"), index=True
    )

    #: True once the installer has explicitly chosen the fail-safe state. ``fail_safe_state``
    #: alone cannot say that, because its default (False) is also a valid choice. PHYSICAL
    #: actions are refused on a device where this is false.
    fail_safe_configured: Mapped[bool] = mapped_column(
        default=False, server_default=sa.false(), nullable=False
    )
    #: Platform-side cap on any "on" duration. Own hardware enforces the same cap on-device.
    max_on_seconds: Mapped[int] = mapped_column(default=300, server_default="300", nullable=False)

    #: Mosquitto PBKDF2 hash of the broker password. The password itself is shown once.
    mqtt_password_hash: Mapped[str | None] = mapped_column(sa.String(200))
    #: Client certificate auth. Only the SHA-256 fingerprint, serial and expiry are stored; the
    #: private key is shown once at issue and never kept.
    mqtt_cert_fingerprint: Mapped[str | None] = mapped_column(sa.String(64))
    mqtt_cert_serial: Mapped[str | None] = mapped_column(sa.String(48))
    mqtt_cert_expires_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    #: Serials of certificates that were replaced or revoked. They feed the broker's CRL.
    mqtt_revoked_cert_serials: Mapped[list[str]] = mapped_column(
        JSON_TYPE, default=list, nullable=False
    )
    #: Set on revoke and rotate. The broker sync clears it once the live connection is closed.
    mqtt_disconnect_pending: Mapped[bool] = mapped_column(
        default=False, server_default=sa.false(), nullable=False
    )
    #: Bumped on every disconnect request. The sync clears the flag only if it still matches the
    #: version it disconnected, so a later rotation is not lost.
    mqtt_disconnect_version: Mapped[int] = mapped_column(
        default=0, server_default="0", nullable=False
    )
    #: Per-device HMAC key, AES-GCM encrypted. Needed server-side to sign commands.
    signing_key_encrypted: Mapped[str | None] = mapped_column(sa.String(400))
    #: Bumped on every key rotation. Part of what a connector's sealed copy is bound to.
    key_version: Mapped[int] = mapped_column(default=1, server_default="1", nullable=False)
    #: Previous key kept until ``previous_key_expires_at`` so reports signed before the device
    #: picked up the new key still verify. Wiped on revoke.
    previous_signing_key_encrypted: Mapped[str | None] = mapped_column(sa.String(400))
    previous_key_expires_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    #: Id of the current HMAC key. ``None`` is the legacy key, which has no id.
    signing_key_id: Mapped[str | None] = mapped_column(sa.String(32))
    previous_signing_key_id: Mapped[str | None] = mapped_column(sa.String(32))
    #: HMAC key pushed to the device by ``key.rotate``, waiting for the first signed report that
    #: names it. Then it becomes current and the old key keeps verifying for the overlap.
    pending_signing_key_encrypted: Mapped[str | None] = mapped_column(sa.String(400))
    pending_signing_key_id: Mapped[str | None] = mapped_column(sa.String(32))
    #: Scheme the platform signs commands with: ``hmac-sha256`` or ``ed25519``. Ed25519 starts
    #: only after the device acknowledged the public key, and then HMAC commands are refused
    #: by the device.
    command_alg: Mapped[str] = mapped_column(
        sa.String(20), default="hmac-sha256", server_default="hmac-sha256", nullable=False
    )
    command_key_id: Mapped[str | None] = mapped_column(sa.String(32))
    command_public_key: Mapped[str | None] = mapped_column(sa.String(64))
    #: Ed25519 seed, AES-GCM encrypted. Needed server-side to sign commands.
    command_private_encrypted: Mapped[str | None] = mapped_column(sa.String(400))
    #: Ids of Ed25519 keys that were replaced. Kept for the audit trail, never accepted again.
    retired_command_key_ids: Mapped[list[str]] = mapped_column(
        JSON_TYPE, default=list, nullable=False
    )
    #: Ed25519 key pushed to the device, waiting for its acknowledgement.
    pending_command_key_id: Mapped[str | None] = mapped_column(sa.String(32))
    pending_command_public_key: Mapped[str | None] = mapped_column(sa.String(64))
    pending_command_private_encrypted: Mapped[str | None] = mapped_column(sa.String(400))
    #: The ``key.rotate`` command in flight, and when it was sent. One rotation at a time.
    pending_rotation_command_id: Mapped[str | None] = mapped_column(sa.String(64))
    pending_rotation_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    #: Admin pin: offer this firmware release to this device instead of the newest one.
    ota_pinned_release_id: Mapped[str | None] = mapped_column(
        sa.ForeignKey("firmware_releases.id", ondelete="SET NULL")
    )
    #: Third-party bearer token, password or header value, encrypted. Never returned.
    secret_encrypted: Mapped[str | None] = mapped_column(sa.String(1000))
    provisioning_token_hash: Mapped[str | None] = mapped_column(
        sa.String(64), unique=True, index=True
    )
    provisioning_expires_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))

    #: Latest reported output state, updated in place. History goes to ``DeviceStateLog``
    #: only when the state changes.
    last_state_on: Mapped[bool | None] = mapped_column()
    last_power_w: Mapped[float | None] = mapped_column()
    last_state_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))

    org: Mapped[Organization] = relationship(back_populates="devices")


class FirmwareRelease(Base, TimestampMixin):
    """One signed firmware build offered to devices. Platform level, not per organisation.

    The manifest text and its Ed25519 signature are stored exactly as signed, so the device
    verifies the same bytes the platform produced. A release is never edited: withdrawing is
    ``halted``, and a rollback is a new release (higher ``version_code``) carrying the older
    image, because devices refuse to go to a lower version.
    """

    __tablename__ = "firmware_releases"
    __table_args__ = (sa.Index("ix_firmware_releases_created_id", "created_at", "id"),)

    id: Mapped[str] = _id_column("fwr")
    version_code: Mapped[int] = mapped_column(sa.BigInteger, unique=True, nullable=False)
    version: Mapped[str] = mapped_column(sa.String(40), nullable=False)
    size: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    sha256: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    rollback_counter: Mapped[int] = mapped_column(default=0, server_default="0", nullable=False)
    min_version_code: Mapped[int] = mapped_column(default=0, server_default="0", nullable=False)
    #: Staged rollout share, 0 to 100.
    rollout_pct: Mapped[int] = mapped_column(default=100, server_default="100", nullable=False)
    key_id: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    manifest_text: Mapped[str] = mapped_column(sa.Text, nullable=False)
    signature: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    image_url: Mapped[str | None] = mapped_column(sa.String(500))
    #: ``active`` or ``halted``.
    status: Mapped[str] = mapped_column(
        sa.String(12), default="active", server_default="active", nullable=False
    )
    #: Set when this release re-ships an older image as a rollback.
    rollback_of_id: Mapped[str | None] = mapped_column(sa.String(32))
    created_by_id: Mapped[str | None] = mapped_column(sa.String(32))


class DeviceCommand(Base, TimestampMixin):
    """One signed command to a device. ``command_id`` is the idempotency key."""

    __tablename__ = "device_commands"
    __table_args__ = (
        sa.Index("ix_device_commands_org_created_id", "org_id", "created_at", "id"),
        sa.Index("ix_device_commands_device_created_id", "device_id", "created_at", "id"),
        sa.Index("ix_device_commands_status_expires", "status", "expires_at"),
        sa.Index("ix_device_commands_revert", "revert_at"),
    )

    id: Mapped[str] = _id_column("dcm")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    device_id: Mapped[str] = mapped_column(
        sa.ForeignKey("devices.id", ondelete="CASCADE"), nullable=False
    )
    command_id: Mapped[str] = mapped_column(sa.String(64), unique=True, nullable=False)
    desired_state: Mapped[bool] = mapped_column(nullable=False)
    duration_s: Mapped[int | None] = mapped_column()
    status: Mapped[CommandStatus] = mapped_column(
        _enum(CommandStatus, "command_status"), default=CommandStatus.PENDING, nullable=False
    )
    #: Nonce of the most recent send. A retry gets a fresh one.
    nonce: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    attempts: Mapped[int] = mapped_column(default=1, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    event_id: Mapped[str | None] = mapped_column(sa.ForeignKey("events.id", ondelete="SET NULL"))
    #: User who issued a manual test command. Null for trigger-driven commands.
    actor_id: Mapped[str | None] = mapped_column(sa.String(32))
    acked_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(sa.String(500))
    #: Third-party devices get no on-device timer we can trust, so the platform turns them off.
    revert_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))


class DeviceStateLog(Base):
    """State history, written only when the reported state changes."""

    __tablename__ = "device_state_log"
    __table_args__ = (sa.Index("ix_device_state_log_device_at_id", "device_id", "at", "id"),)

    id: Mapped[str] = _id_column("dsl")
    device_id: Mapped[str] = mapped_column(
        sa.ForeignKey("devices.id", ondelete="CASCADE"), nullable=False
    )
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    reported_state: Mapped[bool | None] = mapped_column()
    online: Mapped[bool] = mapped_column(default=True, nullable=False)
    power_w: Mapped[float | None] = mapped_column()
    at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), default=_now, nullable=False)


# ============================================================ phase 2 actions


class PushSubscription(Base, TimestampMixin):
    """One browser or installed PWA that agreed to receive Web Push."""

    __tablename__ = "push_subscriptions"
    __table_args__ = (
        sa.Index("ix_push_subscriptions_org_created_id", "org_id", "created_at", "id"),
        sa.Index("ix_push_subscriptions_user", "user_id"),
    )

    id: Mapped[str] = _id_column("pus")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[str] = mapped_column(
        sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    #: The push service URL. It is a bearer capability: anyone holding it with the keys can
    #: push to this browser, so it is never returned by the API after registration.
    endpoint: Mapped[str] = mapped_column(sa.String(1000), unique=True, nullable=False)
    p256dh: Mapped[str] = mapped_column(sa.String(200), nullable=False)
    #: Encrypted at rest with CREDENTIAL_ENCRYPTION_KEY.
    auth_encrypted: Mapped[str] = mapped_column(sa.String(300), nullable=False)
    user_agent: Mapped[str | None] = mapped_column(sa.String(300))
    last_success_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))


class VoiceConsent(Base, TimestampMixin):
    """Record that an organisation holds consent to call a number. Revoked, never deleted."""

    __tablename__ = "voice_consents"
    __table_args__ = (
        sa.Index("ix_voice_consents_org_created_id", "org_id", "created_at", "id"),
        sa.Index("ix_voice_consents_org_phone", "org_id", "phone"),
    )

    id: Mapped[str] = _id_column("vcn")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    phone: Mapped[str] = mapped_column(sa.String(20), nullable=False)
    #: Who the organisation says gave consent, and how, in their own words.
    holder_name: Mapped[str] = mapped_column(sa.String(200), nullable=False)
    evidence: Mapped[str] = mapped_column(sa.String(500), nullable=False)
    granted_by_id: Mapped[str | None] = mapped_column(sa.String(32))
    granted_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=_now, nullable=False
    )
    revoked_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    revoked_by_id: Mapped[str | None] = mapped_column(sa.String(32))


class VoiceQuotaCounter(Base):
    """Calls reserved per organisation and window, so the caps hold under concurrency.

    ``bucket`` is ``h<YYYYMMDDHH>`` (UTC hour) or ``m<YYYYMM>`` (UTC month). A call reserves a
    slot with one conditional UPDATE that only succeeds below the cap, so concurrent deliveries
    cannot both pass.
    """

    __tablename__ = "voice_quota_counters"

    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), primary_key=True
    )
    bucket: Mapped[str] = mapped_column(sa.String(16), primary_key=True)
    count: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)


# ============================================================ phase 4 rules engine


class SensorInput(Base, TimestampMixin):
    """Latest state of one door contact, motion sensor or smoke detector on a device."""

    __tablename__ = "sensor_inputs"
    __table_args__ = (
        sa.UniqueConstraint("device_id", "name", name="uq_sensor_inputs_device_name"),
        sa.Index("ix_sensor_inputs_org_created_id", "org_id", "created_at", "id"),
    )

    id: Mapped[str] = _id_column("sin")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    device_id: Mapped[str] = mapped_column(
        sa.ForeignKey("devices.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(sa.String(40), nullable=False)
    kind: Mapped[SensorKind] = mapped_column(_enum(SensorKind, "sensor_kind"), nullable=False)
    active: Mapped[bool] = mapped_column(default=False, nullable=False)
    #: When ``active`` last flipped, either way.
    last_changed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    #: When the input last went active. Sequence conditions ("door then person") read this.
    last_active_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    last_seen_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    #: When set, this input going active changes the arming mode (a keypad or panic switch).
    arming_mode_on_active: Mapped[ArmingMode | None] = mapped_column(
        _enum(ArmingMode, "sensor_arming_mode")
    )


class SensorHistory(Base):
    """One row per state change of a sensor input. Pruned by the rules worker."""

    __tablename__ = "sensor_history"
    __table_args__ = (
        sa.Index("ix_sensor_history_sensor_at_id", "sensor_id", "at", "id"),
        sa.Index("ix_sensor_history_org_at_id", "org_id", "at", "id"),
        sa.Index("ix_sensor_history_at", "at"),
    )

    id: Mapped[str] = _id_column("sih")
    sensor_id: Mapped[str] = mapped_column(
        sa.ForeignKey("sensor_inputs.id", ondelete="CASCADE"), nullable=False
    )
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    active: Mapped[bool] = mapped_column(nullable=False)
    at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), default=_now, nullable=False)


class ArmingState(Base):
    """Current arming mode of an organisation. One row per org, created on first read."""

    __tablename__ = "arming_states"

    id: Mapped[str] = _id_column("arm")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    mode: Mapped[ArmingMode] = mapped_column(
        _enum(ArmingMode, "arming_mode"), default=ArmingMode.HOME, nullable=False
    )
    changed_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=_now, nullable=False
    )
    changed_by_source: Mapped[ArmingSource] = mapped_column(
        _enum(ArmingSource, "arming_source"), default=ArmingSource.APP, nullable=False
    )
    changed_by_id: Mapped[str | None] = mapped_column(sa.String(32))
    #: Schedule whose window was last applied, so a manual change is not undone on every tick.
    last_schedule_id: Mapped[str | None] = mapped_column(sa.String(32))


class ArmingSchedule(Base, TimestampMixin):
    """Switch to ``mode`` when the weekly window opens."""

    __tablename__ = "arming_schedules"
    __table_args__ = (sa.Index("ix_arming_schedules_org_created_id", "org_id", "created_at", "id"),)

    id: Mapped[str] = _id_column("asc")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(sa.String(120), nullable=False)
    mode: Mapped[ArmingMode] = mapped_column(
        _enum(ArmingMode, "arming_schedule_mode"), nullable=False
    )
    schedule: Mapped[dict[str, Any]] = mapped_column(JSON_TYPE, nullable=False)
    enabled: Mapped[bool] = mapped_column(default=True, nullable=False)


class Rule(Base, TimestampMixin):
    """A condition over detections, zones, time, arming mode, sensors and recent events.

    With ``trigger_id`` set the rule gates that trigger: its events are kept only while the rule
    passes, and a pass adds ``confidence_boost``. Without it the rule is standalone and the
    worker records a firing whenever the condition becomes true.
    """

    __tablename__ = "rules"
    __table_args__ = (
        sa.Index("ix_rules_org_created_id", "org_id", "created_at", "id"),
        sa.Index("ix_rules_trigger_enabled", "trigger_id", "enabled"),
        sa.Index("ix_rules_enabled_org", "enabled", "org_id"),
    )

    id: Mapped[str] = _id_column("rul")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    trigger_id: Mapped[str | None] = mapped_column(sa.ForeignKey("triggers.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(sa.String(120), nullable=False)
    enabled: Mapped[bool] = mapped_column(default=True, nullable=False)
    expression: Mapped[str] = mapped_column(sa.String(500), nullable=False)
    #: Arming modes the rule is active in. Never empty: the API stores all three by default.
    modes: Mapped[list[Any]] = mapped_column(JSON_TYPE, default=list, nullable=False)
    #: Weekly window, same shape as a trigger schedule. Null means always.
    schedule: Mapped[dict[str, Any] | None] = mapped_column(JSON_TYPE)
    #: Added to the event confidence when the rule passes (corroboration), capped at 1.
    confidence_boost: Mapped[float] = mapped_column(default=0.0, nullable=False)
    #: Standalone rules only: the trigger whose actions run when the rule fires. Each firing
    #: creates an Event on that trigger and the ActionOrchestrator handles it like a detection.
    action_trigger_id: Mapped[str | None] = mapped_column(
        sa.ForeignKey("triggers.id", ondelete="SET NULL")
    )
    #: Minimum seconds between firings of a standalone rule.
    cooldown_seconds: Mapped[int] = mapped_column(default=60, nullable=False)
    last_fired_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    #: Whether a standalone rule's condition held on the last evaluation. A firing is recorded on
    #: the false to true edge only.
    last_result: Mapped[bool] = mapped_column(default=False, nullable=False)


class RuleFiring(Base):
    """A standalone rule's condition became true."""

    __tablename__ = "rule_firings"
    __table_args__ = (
        sa.Index("ix_rule_firings_org_fired_id", "org_id", "fired_at", "id"),
        sa.Index("ix_rule_firings_rule_fired_id", "rule_id", "fired_at", "id"),
    )

    id: Mapped[str] = _id_column("rfi")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    rule_id: Mapped[str] = mapped_column(
        sa.ForeignKey("rules.id", ondelete="CASCADE"), nullable=False
    )
    fired_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=_now, nullable=False
    )
    arming_mode: Mapped[str] = mapped_column(sa.String(16), nullable=False)


# ============================================================ notifications and on-call


class NotificationPrefs(Base, TimestampMixin):
    """One row per user, created on first save. No row means defaults."""

    __tablename__ = "notification_prefs"
    __table_args__ = (sa.Index("ix_notification_prefs_org", "org_id"),)

    user_id: Mapped[str] = mapped_column(
        sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    quiet_enabled: Mapped[bool] = mapped_column(
        default=False, server_default=sa.false(), nullable=False
    )
    #: Local wall clock "HH:MM". A range with start after end wraps midnight.
    quiet_start: Mapped[str] = mapped_column(sa.String(5), default="22:00", nullable=False)
    quiet_end: Mapped[str] = mapped_column(sa.String(5), default="07:00", nullable=False)
    quiet_tz: Mapped[str] = mapped_column(sa.String(64), default="UTC", nullable=False)
    #: Critical alerts ignore quiet hours when true.
    critical_bypass: Mapped[bool] = mapped_column(
        default=True, server_default=sa.true(), nullable=False
    )
    #: HOLD queues non-critical alerts until quiet hours end. PUSH sends them as push only.
    quiet_mode: Mapped[str] = mapped_column(sa.String(8), default="HOLD", nullable=False)
    #: ``{"INFO": ["PUSH"], ...}``. A missing severity uses the defaults.
    channels: Mapped[dict[str, Any]] = mapped_column(JSON_TYPE, default=dict, nullable=False)


class OnCallSchedule(Base, TimestampMixin):
    __tablename__ = "oncall_schedules"
    __table_args__ = (sa.Index("ix_oncall_schedules_org_created_id", "org_id", "created_at", "id"),)

    id: Mapped[str] = _id_column("ocs")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(sa.String(120), nullable=False)
    timezone: Mapped[str] = mapped_column(sa.String(64), default="UTC", nullable=False)
    #: Seconds without acknowledgement before the page moves to the next tier.
    escalate_after_seconds: Mapped[int] = mapped_column(default=300, nullable=False)
    enabled: Mapped[bool] = mapped_column(default=True, nullable=False)


class OnCallShift(Base, TimestampMixin):
    """One person on call for a time range. Tier 0 is paged first, then tier 1, and so on."""

    __tablename__ = "oncall_shifts"
    __table_args__ = (
        sa.Index("ix_oncall_shifts_schedule_range", "schedule_id", "starts_at", "ends_at"),
        sa.Index("ix_oncall_shifts_schedule_created_id", "schedule_id", "created_at", "id"),
        sa.Index("ix_oncall_shifts_user", "user_id"),
    )

    id: Mapped[str] = _id_column("ocw")
    schedule_id: Mapped[str] = mapped_column(
        sa.ForeignKey("oncall_schedules.id", ondelete="CASCADE"), nullable=False
    )
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[str] = mapped_column(
        sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    tier: Mapped[int] = mapped_column(default=0, nullable=False)
    starts_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    ends_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)


class OnCallPage(Base, TimestampMixin):
    """An alert sent to whoever is on call, escalating until somebody acknowledges it."""

    __tablename__ = "oncall_pages"
    __table_args__ = (
        # The escalation sweep reads exactly this predicate every minute.
        sa.Index("ix_oncall_pages_due", "status", "next_escalation_at"),
        sa.Index("ix_oncall_pages_org_created_id", "org_id", "created_at", "id"),
    )

    id: Mapped[str] = _id_column("pge")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    schedule_id: Mapped[str] = mapped_column(
        sa.ForeignKey("oncall_schedules.id", ondelete="CASCADE"), nullable=False
    )
    source_id: Mapped[str | None] = mapped_column(
        sa.ForeignKey("camera_sources.id", ondelete="SET NULL")
    )
    severity: Mapped[AlertSeverity] = mapped_column(
        _enum(AlertSeverity, "alert_severity"), nullable=False
    )
    title: Mapped[str] = mapped_column(sa.String(200), nullable=False)
    body: Mapped[str] = mapped_column(sa.String(500), nullable=False)
    url: Mapped[str | None] = mapped_column(sa.String(500))
    status: Mapped[PageStatus] = mapped_column(
        _enum(PageStatus, "page_status"), default=PageStatus.OPEN, nullable=False
    )
    tier: Mapped[int] = mapped_column(default=0, nullable=False)
    #: Users notified at the current tier. Any of them, or an admin, may acknowledge.
    notified_user_ids: Mapped[list[Any]] = mapped_column(JSON_TYPE, default=list, nullable=False)
    next_escalation_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    escalation_count: Mapped[int] = mapped_column(default=0, nullable=False)
    acked_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    acked_by_id: Mapped[str | None] = mapped_column(sa.ForeignKey("users.id", ondelete="SET NULL"))


class HeldNotification(Base, TimestampMixin):
    """A non-critical alert held back by quiet hours, released by a sweep when they end."""

    __tablename__ = "held_notifications"
    __table_args__ = (
        sa.Index("ix_held_notifications_due", "status", "release_at"),
        sa.Index("ix_held_notifications_user_created_id", "user_id", "created_at", "id"),
    )

    id: Mapped[str] = _id_column("hld")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[str] = mapped_column(
        sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    severity: Mapped[AlertSeverity] = mapped_column(
        _enum(AlertSeverity, "alert_severity"), nullable=False
    )
    channel: Mapped[NotificationChannel] = mapped_column(
        _enum(NotificationChannel, "notification_channel"), nullable=False
    )
    title: Mapped[str] = mapped_column(sa.String(200), nullable=False)
    body: Mapped[str] = mapped_column(sa.String(500), nullable=False)
    url: Mapped[str | None] = mapped_column(sa.String(500))
    release_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    status: Mapped[HeldStatus] = mapped_column(
        _enum(HeldStatus, "held_status"), default=HeldStatus.HELD, nullable=False
    )


class CameraAlert(Base, TimestampMixin):
    """Offline and tamper findings. Separate from ``events``, which belong to a trigger."""

    __tablename__ = "camera_alerts"
    __table_args__ = (
        sa.Index("ix_camera_alerts_org_created_id", "org_id", "created_at", "id"),
        sa.Index("ix_camera_alerts_source_open", "source_id", "kind", "resolved_at"),
    )

    id: Mapped[str] = _id_column("cal")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    source_id: Mapped[str] = mapped_column(
        sa.ForeignKey("camera_sources.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[CameraAlertKind] = mapped_column(
        _enum(CameraAlertKind, "camera_alert_kind"), nullable=False
    )
    severity: Mapped[AlertSeverity] = mapped_column(
        _enum(AlertSeverity, "alert_severity"), nullable=False
    )
    summary: Mapped[str] = mapped_column(sa.String(300), nullable=False)
    detail: Mapped[dict[str, Any]] = mapped_column(JSON_TYPE, default=dict, nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))


# ---------------------------------------------------------------- plans, metering, billing


class Plan(Base, TimestampMixin):
    """A commercial plan. ``limits`` maps a metric name to a monthly cap (or a cap on cameras
    and storage). A metric absent from ``limits`` is unlimited."""

    __tablename__ = "plans"

    id: Mapped[str] = _id_column("pln")
    key: Mapped[str] = mapped_column(sa.String(32), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(sa.String(80), nullable=False)
    price_cents: Mapped[int] = mapped_column(default=0, nullable=False)
    #: Percent of a limit at which the soft warning starts.
    soft_threshold_pct: Mapped[int] = mapped_column(default=80, nullable=False)
    limits: Mapped[dict[str, Any]] = mapped_column(JSON_TYPE, default=dict, nullable=False)
    #: The processor's price id for hosted checkout. Empty for plans that are not sold online.
    processor_price_id: Mapped[str | None] = mapped_column(sa.String(120))
    active: Mapped[bool] = mapped_column(default=True, nullable=False)


class OrgPlanState(Base):
    """Which plan an org is on and the processor ids that tie it to a subscription.

    Only opaque processor ids are kept. No card number, expiry or billing address is stored; the
    hosted checkout and portal pages collect and hold them.
    """

    __tablename__ = "org_plan_state"
    __table_args__ = (sa.Index("ix_org_plan_state_customer", "customer_id"),)

    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), primary_key=True
    )
    plan_key: Mapped[str] = mapped_column(sa.String(32), default="free", nullable=False)
    #: active | trialing | past_due | canceled
    status: Mapped[str] = mapped_column(sa.String(16), default="active", nullable=False)
    provider: Mapped[str | None] = mapped_column(sa.String(24))
    customer_id: Mapped[str | None] = mapped_column(sa.String(120))
    subscription_id: Mapped[str | None] = mapped_column(sa.String(120))
    current_period_end: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    #: Provider timestamp of the newest event applied. Older events are ignored.
    last_event_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=_now, onupdate=_now, nullable=False
    )


class UsageMeter(Base):
    """Monthly per-org counters. Partitioned by ``period`` on Postgres (see the migration).

    The primary key leads with ``period`` because Postgres requires the partition key in every
    unique constraint. ``dimension`` is the action channel for ``actions`` and empty otherwise.
    Counters are additive except the gauges (``cameras``, ``storage_bytes``), which are
    overwritten with the latest snapshot.
    """

    __tablename__ = "usage_meter"
    __table_args__ = {"info": {"partitioned": True}}

    period: Mapped[str] = mapped_column(sa.String(6), primary_key=True)
    org_id: Mapped[str] = mapped_column(sa.String(32), primary_key=True)
    metric: Mapped[str] = mapped_column(sa.String(24), primary_key=True)
    dimension: Mapped[str] = mapped_column(sa.String(24), primary_key=True, default="")
    value: Mapped[int] = mapped_column(sa.BigInteger, default=0, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=_now, nullable=False
    )


class QuotaOverride(Base, TimestampMixin):
    """A platform-admin override of one metric's limit for one org. ``limit_value`` null means
    unlimited. An expired override is ignored."""

    __tablename__ = "quota_overrides"
    __table_args__ = (sa.UniqueConstraint("org_id", "metric", name="uq_quota_override_org_metric"),)

    id: Mapped[str] = _id_column("qov")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    metric: Mapped[str] = mapped_column(sa.String(24), nullable=False)
    limit_value: Mapped[int | None] = mapped_column(sa.BigInteger)
    expires_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    reason: Mapped[str] = mapped_column(sa.String(300), nullable=False)
    created_by_id: Mapped[str | None] = mapped_column(
        sa.ForeignKey("users.id", ondelete="SET NULL")
    )


class BillingEvent(Base):
    """One processor webhook event. ``(provider, event_id)`` is unique, which is what makes
    redelivery harmless. The payload is not kept, only its hash, so nothing the processor sent
    beyond the fields we act on is stored."""

    __tablename__ = "billing_events"
    __table_args__ = (
        sa.UniqueConstraint("provider", "event_id", name="uq_billing_event_provider_event"),
        sa.Index("ix_billing_events_received_id", "received_at", "id"),
    )

    id: Mapped[str] = _id_column("bev")
    provider: Mapped[str] = mapped_column(sa.String(24), nullable=False)
    event_id: Mapped[str] = mapped_column(sa.String(120), nullable=False)
    type: Mapped[str] = mapped_column(sa.String(60), nullable=False)
    org_id: Mapped[str | None] = mapped_column(sa.String(32))
    #: applied | ignored
    outcome: Mapped[str] = mapped_column(sa.String(40), nullable=False)
    payload_sha256: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    received_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=_now, nullable=False
    )


class ModelCost(Base):
    """Cost of model calls for one inference result, by org, camera and trigger.

    ``cost_micros`` is millionths of a US dollar. Rows are append-only and meant to be rolled up
    and pruned (see docs/SCALABILITY.md); the margin report reads them with a ``created_at``
    range and the ``(org_id, created_at)`` index.
    """

    __tablename__ = "model_costs"
    __table_args__ = (
        sa.Index("ix_model_costs_org_created", "org_id", "created_at"),
        sa.Index("ix_model_costs_created", "created_at"),
    )

    id: Mapped[str] = _id_column("mco")
    org_id: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    source_id: Mapped[str | None] = mapped_column(sa.String(32))
    trigger_id: Mapped[str | None] = mapped_column(sa.String(32))
    #: detect | pose | vlm
    kind: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    binding_id: Mapped[str | None] = mapped_column(sa.String(32))
    calls: Mapped[int] = mapped_column(default=1, nullable=False)
    cost_micros: Mapped[int] = mapped_column(sa.BigInteger, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=_now, nullable=False
    )


# ============================================================ public API and compliance


class PublicApiKey(Base):
    """Customer-issued credential for ``/api/public/v1``.

    Distinct from ``ApiKey`` (connector credentials). The full key is shown once at creation;
    only its SHA-256 and a short prefix are stored. The key is 32 random bytes, so a plain hash
    (not a slow password hash) is appropriate and keeps the per-request check cheap.
    """

    __tablename__ = "public_api_keys"
    __table_args__ = (
        sa.Index("ix_public_api_keys_org_created", "org_id", "created_at", "id"),
        sa.Index("ix_public_api_keys_prefix", "key_prefix"),
    )

    id: Mapped[str] = _id_column("pak")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(sa.String(120), nullable=False)
    key_prefix: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    key_hash: Mapped[str] = mapped_column(sa.String(64), unique=True, nullable=False)
    scopes: Mapped[list[Any]] = mapped_column(JSON_TYPE, default=list, nullable=False)
    #: Optional per-key ceiling in requests per minute, never above the plan limit.
    rate_limit_per_minute: Mapped[int | None]
    created_by_id: Mapped[str | None] = mapped_column(
        sa.ForeignKey("users.id", ondelete="SET NULL")
    )
    last_used_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=_now, nullable=False
    )


class WebhookEndpoint(Base, TimestampMixin):
    """Customer URL that receives signed event notifications."""

    __tablename__ = "webhook_endpoints"
    __table_args__ = (sa.Index("ix_webhook_endpoints_org_created", "org_id", "created_at", "id"),)

    id: Mapped[str] = _id_column("whe")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    url: Mapped[str] = mapped_column(sa.String(500), nullable=False)
    description: Mapped[str | None] = mapped_column(sa.String(200))
    #: Event types delivered. ``["*"]`` means all.
    event_types: Mapped[list[Any]] = mapped_column(JSON_TYPE, default=list, nullable=False)
    #: AES-GCM sealed signing secret (it must be readable to sign).
    secret_encrypted: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: Previous secret, still used to sign until ``previous_secret_expires_at`` (rotation overlap).
    previous_secret_encrypted: Mapped[str | None] = mapped_column(sa.Text)
    previous_secret_expires_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    active: Mapped[bool] = mapped_column(default=True, nullable=False)
    consecutive_failures: Mapped[int] = mapped_column(default=0, nullable=False)
    disabled_reason: Mapped[str | None] = mapped_column(sa.String(200))


class WebhookDelivery(Base):
    """One attempt series for one (endpoint, event). The delivery log."""

    __tablename__ = "webhook_deliveries"
    __table_args__ = (
        sa.Index("ix_webhook_deliveries_endpoint_created", "endpoint_id", "created_at", "id"),
        # The retry sweep scans on this every few seconds across every tenant.
        sa.Index("ix_webhook_deliveries_due", "status", "next_attempt_at"),
        sa.Index("ix_webhook_deliveries_created", "created_at"),
    )

    id: Mapped[str] = _id_column("whd")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    endpoint_id: Mapped[str] = mapped_column(
        sa.ForeignKey("webhook_endpoints.id", ondelete="CASCADE"), nullable=False
    )
    event_type: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON_TYPE, default=dict, nullable=False)
    #: pending | delivered | failed
    status: Mapped[str] = mapped_column(sa.String(16), default="pending", nullable=False)
    attempts: Mapped[int] = mapped_column(default=0, nullable=False)
    next_attempt_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    last_status_code: Mapped[int | None]
    last_error: Mapped[str | None] = mapped_column(sa.String(300))
    delivered_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=_now, nullable=False
    )


class DataExport(Base, TimestampMixin):
    """Tenant data export job (GDPR Art. 15/20, CCPA right to know)."""

    __tablename__ = "data_exports"
    __table_args__ = (
        sa.Index("ix_data_exports_org_created", "org_id", "created_at", "id"),
        sa.Index("ix_data_exports_status", "status", "created_at"),
    )

    id: Mapped[str] = _id_column("exp")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    requested_by_id: Mapped[str | None] = mapped_column(
        sa.ForeignKey("users.id", ondelete="SET NULL")
    )
    #: pending | running | ready | failed | expired
    status: Mapped[str] = mapped_column(sa.String(16), default="pending", nullable=False)
    storage_key: Mapped[str | None] = mapped_column(sa.String(500))
    size_bytes: Mapped[int | None] = mapped_column(sa.BigInteger)
    counts: Mapped[dict[str, Any]] = mapped_column(JSON_TYPE, default=dict, nullable=False)
    error: Mapped[str | None] = mapped_column(sa.String(300))
    started_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    #: The package is deleted from storage after this instant.
    expires_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))


class DeletionRequest(Base, TimestampMixin):
    """Tenant deletion. ``org_id`` is deliberately not a foreign key: the receipt must outlive
    the organisation, and it holds no personal data."""

    __tablename__ = "deletion_requests"
    __table_args__ = (
        sa.Index("ix_deletion_requests_due", "status", "scheduled_for"),
        sa.Index("ix_deletion_requests_org", "org_id"),
        sa.Index("ix_deletion_requests_created_id", "created_at", "id"),
    )

    id: Mapped[str] = _id_column("del")
    org_id: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    requested_by_id: Mapped[str | None] = mapped_column(sa.String(32))
    #: scheduled | cancelled | running | completed
    status: Mapped[str] = mapped_column(sa.String(16), default="scheduled", nullable=False)
    scheduled_for: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    #: Counts per table and the number of objects removed. No personal data.
    receipt: Mapped[dict[str, Any]] = mapped_column(JSON_TYPE, default=dict, nullable=False)


class LegalHold(Base, TimestampMixin):
    """While active, retention reapers skip the org and its deletion cannot run."""

    __tablename__ = "legal_holds"
    __table_args__ = (
        sa.Index("ix_legal_holds_org", "org_id", "released_at"),
        sa.Index("ix_legal_holds_created_id", "created_at", "id"),
    )

    id: Mapped[str] = _id_column("hld")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    reason: Mapped[str] = mapped_column(sa.String(300), nullable=False)
    placed_by_id: Mapped[str | None] = mapped_column(sa.ForeignKey("users.id", ondelete="SET NULL"))
    released_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    released_by_id: Mapped[str | None] = mapped_column(
        sa.ForeignKey("users.id", ondelete="SET NULL")
    )


class PrivacyMask(Base, TimestampMixin):
    """A polygon in normalised 0..1 coordinates, filled black or blurred by ingest."""

    __tablename__ = "privacy_masks"
    __table_args__ = (sa.Index("ix_privacy_masks_source", "source_id"),)

    id: Mapped[str] = _id_column("msk")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    source_id: Mapped[str] = mapped_column(
        sa.ForeignKey("camera_sources.id", ondelete="CASCADE"), nullable=False
    )
    #: black | blur
    mode: Mapped[str] = mapped_column(sa.String(8), default="black", nullable=False)
    polygon: Mapped[list[Any]] = mapped_column(JSON_TYPE, default=list, nullable=False)


class CameraThreshold(Base, TimestampMixin):
    """Learned (or admin-set) confidence offset for one camera (P6-01).

    ``adjustment`` is added to each trigger's own threshold and is always inside the hard bounds
    enforced by ``services.feedback_learning``. An ``override`` freezes automatic changes.
    """

    __tablename__ = "camera_thresholds"
    __table_args__ = (sa.UniqueConstraint("source_id", name="uq_camera_thresholds_source"),)

    id: Mapped[str] = _id_column("cth")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    source_id: Mapped[str] = mapped_column(
        sa.ForeignKey("camera_sources.id", ondelete="CASCADE"), nullable=False
    )
    adjustment: Mapped[float] = mapped_column(default=0.0, nullable=False)
    override: Mapped[bool] = mapped_column(default=False, nullable=False)
    last_adjusted_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))


class CameraThresholdHistory(Base):
    """Every change to a camera's adjustment, with the sample counts that justified it."""

    __tablename__ = "camera_threshold_history"
    __table_args__ = (sa.Index("ix_cth_history_source_created", "source_id", "created_at", "id"),)

    id: Mapped[str] = _id_column("cthh")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    source_id: Mapped[str] = mapped_column(
        sa.ForeignKey("camera_sources.id", ondelete="CASCADE"), nullable=False
    )
    old_adjustment: Mapped[float] = mapped_column(nullable=False)
    new_adjustment: Mapped[float] = mapped_column(nullable=False)
    #: auto | override | reset
    reason: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    true_positives: Mapped[int] = mapped_column(default=0, nullable=False)
    false_positives: Mapped[int] = mapped_column(default=0, nullable=False)
    actor_id: Mapped[str | None] = mapped_column(sa.String(32))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=_now, nullable=False
    )


class FewshotExample(Base):
    """A confirmed or rejected event attached to one camera's VLM prompt (P6-02).

    Tenant scoped by ``org_id`` and ``source_id``, never read across organisations. Holds only
    sanitised text and the key of a stored frame, not the frame itself.
    """

    __tablename__ = "fewshot_examples"
    __table_args__ = (
        sa.UniqueConstraint("source_id", "event_id", name="uq_fewshot_source_event"),
        sa.Index("ix_fewshot_source_created", "source_id", "created_at", "id"),
    )

    id: Mapped[str] = _id_column("fsx")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    source_id: Mapped[str] = mapped_column(
        sa.ForeignKey("camera_sources.id", ondelete="CASCADE"), nullable=False
    )
    event_id: Mapped[str] = mapped_column(
        sa.ForeignKey("events.id", ondelete="CASCADE"), nullable=False
    )
    #: confirmed | rejected
    label: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    frame_key: Mapped[str | None] = mapped_column(sa.String(500))
    description: Mapped[str] = mapped_column(sa.String(300), nullable=False)
    created_by: Mapped[str | None] = mapped_column(sa.String(32))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=_now, nullable=False
    )


class NlDraft(Base):
    """A trigger or rule drafted from plain text (P6-03). Never active by itself.

    ``payload`` holds the validated draft. Nothing the draft describes exists until an admin
    confirms it through the separate confirm endpoint, which creates the trigger or rule and
    records its id in ``result_id``. ``text`` is the sanitised request, not the raw input.
    """

    __tablename__ = "nl_drafts"
    __table_args__ = (sa.Index("ix_nl_drafts_org_created", "org_id", "created_at", "id"),)

    id: Mapped[str] = _id_column("nld")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    created_by: Mapped[str | None] = mapped_column(sa.String(32))
    #: trigger | rule
    kind: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    #: draft | activated | discarded
    status: Mapped[str] = mapped_column(sa.String(16), default="draft", nullable=False)
    text: Mapped[str] = mapped_column(sa.String(600), nullable=False)
    provider: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON_TYPE, default=dict, nullable=False)
    warnings: Mapped[list[Any]] = mapped_column(JSON_TYPE, default=list, nullable=False)
    #: True when the draft holds a PHYSICAL or HIGH_CONSEQUENCE action. Confirming it needs the
    #: owner role and ``confirmPhysical`` in the request.
    needs_physical_confirm: Mapped[bool] = mapped_column(default=False, nullable=False)
    result_id: Mapped[str | None] = mapped_column(sa.String(32))
    activated_by: Mapped[str | None] = mapped_column(sa.String(32))
    activated_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=_now, nullable=False
    )


class EventEmbedding(Base):
    """Embedding of one event description for semantic search (P6-04).

    ``vector`` is JSON on every database and is what search reads. On PostgreSQL the migration
    also adds a pgvector ``vec`` column and index that this model does not map. Always read with
    ``org_id`` in the predicate. Derived data: covered by export, deletion and retention.
    """

    __tablename__ = "event_embeddings"
    __table_args__ = (
        sa.UniqueConstraint("event_id", name="uq_event_embeddings_event"),
        sa.Index("ix_event_embeddings_org_created", "org_id", "created_at", "id"),
    )

    id: Mapped[str] = _id_column("emb")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    event_id: Mapped[str] = mapped_column(
        sa.ForeignKey("events.id", ondelete="CASCADE"), nullable=False
    )
    source_id: Mapped[str] = mapped_column(
        sa.ForeignKey("camera_sources.id", ondelete="CASCADE"), nullable=False
    )
    provider: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    model: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    dim: Mapped[int] = mapped_column(nullable=False)
    vector: Mapped[list[Any]] = mapped_column(JSON_TYPE, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=_now, nullable=False
    )


class EvalSet(Base):
    """A labelled evaluation set for one preset (P6-05). Tenant data, owned by one organisation."""

    __tablename__ = "eval_sets"
    __table_args__ = (sa.Index("ix_eval_sets_org_created", "org_id", "created_at", "id"),)

    id: Mapped[str] = _id_column("evs")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(sa.String(80), nullable=False)
    #: A registered preset id, or ``custom`` for a set used to validate a custom detector.
    preset_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    created_by: Mapped[str | None] = mapped_column(sa.String(32))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=_now, nullable=False
    )


class EvalItem(Base):
    """One sanitised scene description with its expected label."""

    __tablename__ = "eval_items"
    __table_args__ = (sa.Index("ix_eval_items_set_created", "set_id", "created_at", "id"),)

    id: Mapped[str] = _id_column("evi")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    set_id: Mapped[str] = mapped_column(
        sa.ForeignKey("eval_sets.id", ondelete="CASCADE"), nullable=False
    )
    description: Mapped[str] = mapped_column(sa.String(240), nullable=False)
    #: True when this item should raise an alert.
    expected: Mapped[bool] = mapped_column(nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=_now, nullable=False
    )


class CustomDetector(Base):
    """A few-shot detector built from tenant examples (P6-08). Tenant-only, never global.

    ``revision`` increases on every change to the prompt, threshold or examples, and a
    publishable evaluation run must be for the current revision.
    """

    __tablename__ = "custom_detectors"
    __table_args__ = (sa.Index("ix_custom_detectors_org_created", "org_id", "created_at", "id"),)

    id: Mapped[str] = _id_column("cdt")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(sa.String(80), nullable=False)
    prompt: Mapped[str] = mapped_column(sa.String(400), nullable=False)
    threshold: Mapped[float] = mapped_column(sa.Float, default=0.3, nullable=False)
    #: draft | validated | published
    status: Mapped[str] = mapped_column(sa.String(16), default="draft", nullable=False)
    revision: Mapped[int] = mapped_column(default=1, nullable=False)
    last_run_id: Mapped[str | None] = mapped_column(sa.String(32))
    created_by: Mapped[str | None] = mapped_column(sa.String(32))
    published_by: Mapped[str | None] = mapped_column(sa.String(32))
    published_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=_now, nullable=False
    )


class DetectorExample(Base):
    __tablename__ = "detector_examples"
    __table_args__ = (
        sa.Index("ix_detector_examples_det_created", "detector_id", "created_at", "id"),
    )

    id: Mapped[str] = _id_column("cde")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    detector_id: Mapped[str] = mapped_column(
        sa.ForeignKey("custom_detectors.id", ondelete="CASCADE"), nullable=False
    )
    #: positive | negative
    label: Mapped[str] = mapped_column(sa.String(8), nullable=False)
    description: Mapped[str] = mapped_column(sa.String(240), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=_now, nullable=False
    )


class EvalRun(Base):
    """Stored result of running a trigger configuration over an evaluation set."""

    __tablename__ = "eval_runs"
    __table_args__ = (sa.Index("ix_eval_runs_org_created", "org_id", "created_at", "id"),)

    id: Mapped[str] = _id_column("evr")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    set_id: Mapped[str] = mapped_column(
        sa.ForeignKey("eval_sets.id", ondelete="CASCADE"), nullable=False
    )
    detector_id: Mapped[str | None] = mapped_column(
        sa.ForeignKey("custom_detectors.id", ondelete="SET NULL")
    )
    detector_revision: Mapped[int | None] = mapped_column()
    preset_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    prompt: Mapped[str] = mapped_column(sa.String(400), nullable=False)
    threshold: Mapped[float] = mapped_column(sa.Float, nullable=False)
    judge: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    metrics: Mapped[dict[str, Any]] = mapped_column(JSON_TYPE, default=dict, nullable=False)
    passed: Mapped[bool] = mapped_column(default=False, nullable=False)
    created_by: Mapped[str | None] = mapped_column(sa.String(32))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=_now, nullable=False
    )


class Incident(Base):
    """A group of events a person treats as one occurrence (P6-07).

    The grouping, title and status are human input. ``summary`` is a model suggestion: it stays
    ``suggested`` until a person accepts it, and it is never sent anywhere by itself.
    """

    __tablename__ = "incidents"
    __table_args__ = (sa.Index("ix_incidents_org_opened", "org_id", "opened_at", "id"),)

    id: Mapped[str] = _id_column("inc")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    title: Mapped[str] = mapped_column(sa.String(120), nullable=False)
    #: open | closed
    status: Mapped[str] = mapped_column(sa.String(12), default="open", nullable=False)
    created_by: Mapped[str | None] = mapped_column(sa.String(32))
    opened_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=_now, nullable=False
    )
    closed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    #: Suggested summary text. Built from sanitised data, never trusted as instructions.
    summary: Mapped[str | None] = mapped_column(sa.String(1200))
    #: none | suggested | accepted | rejected
    summary_status: Mapped[str] = mapped_column(sa.String(12), default="none", nullable=False)
    summary_provider: Mapped[str | None] = mapped_column(sa.String(32))
    summary_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    summary_decided_by: Mapped[str | None] = mapped_column(sa.String(32))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=_now, nullable=False
    )


class IncidentEvent(Base):
    """Membership of an event in an incident. An event can belong to several incidents."""

    __tablename__ = "incident_events"
    __table_args__ = (
        sa.UniqueConstraint("incident_id", "event_id", name="uq_incident_events"),
        sa.Index("ix_incident_events_org_event", "org_id", "event_id"),
    )

    id: Mapped[str] = _id_column("ine")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    incident_id: Mapped[str] = mapped_column(
        sa.ForeignKey("incidents.id", ondelete="CASCADE"), nullable=False
    )
    event_id: Mapped[str] = mapped_column(
        sa.ForeignKey("events.id", ondelete="CASCADE"), nullable=False
    )
    added_by: Mapped[str | None] = mapped_column(sa.String(32))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=_now, nullable=False
    )


class MonitoringIntegration(Base, TimestampMixin):
    """Where a tenant's verified alerts may be forwarded: a licensed monitoring service (P6-06).

    ``secret_encrypted`` is the AES-GCM sealed signing secret, the same scheme as outbound
    webhooks. It is never returned after creation or written to the export.
    """

    __tablename__ = "monitoring_integrations"
    __table_args__ = (sa.Index("ix_monitoring_integrations_org", "org_id", "created_at", "id"),)

    id: Mapped[str] = _id_column("mon")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(sa.String(80), nullable=False)
    #: json | contact_id | sia_dcs
    format: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    url: Mapped[str] = mapped_column(sa.String(500), nullable=False)
    secret_encrypted: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: Account number assigned by the monitoring service.
    account: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    enabled: Mapped[bool] = mapped_column(default=False, nullable=False)
    consecutive_failures: Mapped[int] = mapped_column(default=0, nullable=False)
    disabled_reason: Mapped[str | None] = mapped_column(sa.String(200))
    created_by: Mapped[str | None] = mapped_column(sa.String(32))


class MonitoringForward(Base):
    """One verified alert forwarded to one integration. The delivery log and the dedupe record."""

    __tablename__ = "monitoring_forwards"
    __table_args__ = (
        # One forward per (integration, event): a repeated request cannot alert twice.
        sa.UniqueConstraint("integration_id", "event_id", name="uq_monitoring_forwards_event"),
        sa.Index("ix_monitoring_forwards_org_created", "org_id", "created_at", "id"),
        sa.Index("ix_monitoring_forwards_due", "status", "next_attempt_at"),
    )

    id: Mapped[str] = _id_column("mfw")
    org_id: Mapped[str] = mapped_column(
        sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    integration_id: Mapped[str] = mapped_column(
        sa.ForeignKey("monitoring_integrations.id", ondelete="CASCADE"), nullable=False
    )
    event_id: Mapped[str] = mapped_column(
        sa.ForeignKey("events.id", ondelete="CASCADE"), nullable=False
    )
    incident_id: Mapped[str | None] = mapped_column(sa.String(32))
    #: pending | delivered | failed | cancelled
    status: Mapped[str] = mapped_column(sa.String(12), default="pending", nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON_TYPE, default=dict, nullable=False)
    #: ``feedback`` or ``acknowledgement``: how a person verified the alert.
    verified_via: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    requested_by: Mapped[str | None] = mapped_column(sa.String(32))
    attempts: Mapped[int] = mapped_column(default=0, nullable=False)
    next_attempt_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    last_status_code: Mapped[int | None]
    last_error: Mapped[str | None] = mapped_column(sa.String(300))
    delivered_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=_now, nullable=False
    )
