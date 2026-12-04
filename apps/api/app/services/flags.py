"""Feature flags.

Evaluation order, most specific first: user rule, org rule, plan rule, global value, then the
default defined in code. A flag unknown to both the database and the code is off.

Kill switches (``kind == "kill_switch"``) are the exception: when the global value is off they
win over every scoped rule, so an emergency disable cannot be undone by a stray override.

Percentage rollout is stable: a user's bucket is a hash of ``key:user_id`` in 0..99, so raising
the percentage only ever adds users.

The definitions and rules are read as one snapshot and cached per process for 30 seconds. Admin
writes invalidate the local cache immediately. Cross-process invalidation over Redis pub/sub is
not wired yet, so other replicas converge within the TTL (see docs/ADMIN_AND_FLAGS.md). Kill
switches are the exception: ``is_enabled_uncached`` reads them straight from the database.
"""

from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass, field

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import FeatureFlag, FeatureFlagRule

log = logging.getLogger(__name__)

CACHE_TTL_SECONDS = 30.0

KINDS = ("feature", "ui_component", "kill_switch", "experiment")
SCOPES = ("user", "org", "plan")


@dataclass(frozen=True, slots=True)
class FlagDefault:
    key: str
    kind: str
    description: str
    enabled: bool = True
    critical: bool = False


def _feature(key: str, description: str, *, enabled: bool = True) -> FlagDefault:
    return FlagDefault(key, "feature", description, enabled)


def _ui(key: str, description: str) -> FlagDefault:
    return FlagDefault(key, "ui_component", description, True)


#: Existing features default on. Modules not built yet default off so they ship dark.
DEFAULT_FLAGS: tuple[FlagDefault, ...] = (
    _feature("feature.devices", "Device registry and provisioning", enabled=False),
    _feature("feature.relay_actions", "Relay and switch actions on devices", enabled=False),
    _feature("feature.webhooks", "Outbound webhooks", enabled=False),
    _feature("feature.push", "Mobile and web push notifications", enabled=False),
    _feature("feature.voice", "Voice call alerts", enabled=False),
    _feature("feature.rules", "Rules engine", enabled=False),
    _feature(
        "feature.rules_engine",
        "Rule conditions, arming modes, sensor inputs and cross-camera fusion",
        enabled=False,
    ),
    _feature("feature.connector", "On-site connector", enabled=False),
    _feature(
        "feature.device_client_certs",
        "Issue per-device broker client certificates (fingerprint stored, CRL on revoke)",
        enabled=False,
    ),
    _feature(
        "feature.broker_live_disconnect",
        "Close a device's live broker connection after revoke or credential rotation",
        enabled=False,
    ),
    _feature(
        "feature.broker_sync_lease",
        "Coordinate the broker file sync between API replicas with a shared lease",
        enabled=True,
    ),
    _feature(
        "feature.third_party_rate_limits",
        "Per-minute and per-hour on-command limits for third-party devices",
        enabled=False,
    ),
    _feature(
        "feature.device_offline_notifications",
        "Push notification to the organisation when a device goes offline",
        enabled=False,
    ),
    _feature(
        "feature.device_command_alerts",
        "Audit entry and push message when a device command gets no acknowledgement",
        enabled=False,
    ),
    _feature(
        "feature.connector_device_keys",
        "Distribute device signing keys to a connector, with rotation overlap",
        enabled=False,
    ),
    _feature(
        "feature.device_ed25519",
        "Sign device commands with a per-device Ed25519 key (the device holds only the public key)",
        enabled=False,
    ),
    _feature(
        "feature.device_key_push",
        "Rotate device keys over the signed command channel, with an overlap window",
        enabled=False,
    ),
    _feature(
        "feature.ota",
        "Signed firmware releases, staged rollout and per-device pins",
        enabled=False,
    ),
    _feature(
        "feature.connector_clips",
        "Accept signed video clip uploads from a connector",
        enabled=False,
    ),
    _feature(
        "feature.connector_discovery",
        "Scan the site network for ONVIF cameras through a connector",
        enabled=False,
    ),
    _feature(
        "feature.browser_camera",
        "Use a phone or laptop camera as a source (WebRTC to MediaMTX)",
        enabled=False,
    ),
    _feature("feature.http_cameras", "MJPEG and HLS URL camera sources", enabled=False),
    _feature("feature.onvif_discovery", "ONVIF WS-Discovery of IP cameras", enabled=False),
    _feature("feature.invites", "Invite teammates by email with a role", enabled=False),
    _feature("feature.password_reset", "Self-service password reset by email", enabled=False),
    _feature(
        "feature.email_verification",
        "Email verification; unverified accounts cannot add actions that send messages",
        enabled=False,
    ),
    _feature(
        "feature.two_factor",
        "TOTP two-factor sign-in with recovery codes (admin roles must enrol)",
        enabled=False,
    ),
    _feature(
        "feature.cookie_sessions",
        "Short-lived Socket.IO tickets for the httpOnly-cookie web session",
        enabled=True,
    ),
    _feature(
        "feature.metering",
        "Per-org usage counters: cameras, frames, VLM calls, actions by channel, storage",
        enabled=False,
    ),
    _feature(
        "feature.quotas",
        "Plan limits with soft warning, hard block and admin override",
        enabled=False,
    ),
    _feature(
        "feature.billing",
        "Hosted checkout and portal, plan state from processor webhooks",
        enabled=False,
    ),
    _feature(
        "feature.cost_tracking",
        "Per-tenant model cost records and the margin report",
        enabled=False,
    ),
    _feature(
        "feature.oncall",
        "On-call schedules with escalation to the next person when a page is not acknowledged",
        enabled=False,
    ),
    _feature(
        "feature.quiet_hours",
        "Per-user quiet hours: hold or downgrade non-critical alerts, critical may bypass",
        enabled=False,
    ),
    _feature(
        "feature.channel_prefs",
        "Per-user choice of email, SMS, voice and push for each alert severity",
        enabled=False,
    ),
    _feature(
        "feature.onvif_profiles",
        "Read ONVIF media profiles and stream URIs from a camera address",
        enabled=False,
    ),
    _feature(
        "feature.connection_test",
        "Camera connection test: grab one frame and report codec, resolution and latency",
        enabled=False,
    ),
    _feature(
        "feature.onboarding_wizard",
        "Guided camera setup: pick, credentials, test, zones, preset trigger, review",
        enabled=False,
    ),
    _feature(
        "feature.camera_offline_alerts",
        "Raise an alert and notify admins when a camera stops sending frames",
        enabled=False,
    ),
    _feature(
        "feature.tamper_alerts",
        "Raise an alert and notify admins when a camera is blocked or moved",
        enabled=False,
    ),
    _feature(
        "feature.public_api",
        "Customer API keys and the versioned public API at /api/public/v1",
        enabled=False,
    ),
    _feature(
        "feature.outbound_webhooks",
        "Signed outbound webhook endpoints with retries and a delivery log",
        enabled=False,
    ),
    _feature(
        "feature.public_api_rate_limits",
        "Per-key and per-organisation rate limits by plan on the public API",
        enabled=False,
    ),
    _feature(
        "feature.tenant_export",
        "Asynchronous tenant data export delivered by a time-limited signed link",
        enabled=False,
    ),
    _feature(
        "feature.tenant_deletion",
        "Tenant deletion with a grace period, hard delete and a receipt",
        enabled=False,
    ),
    _feature(
        "feature.retention_settings",
        "Per-organisation and per-camera retention settings bounded by plan",
        enabled=False,
    ),
    _feature(
        "feature.privacy_masking",
        "Polygon privacy masks applied by ingest before analysis and storage",
        enabled=False,
    ),
    _feature(
        "feature.feedback_thresholds",
        "Per-camera confidence threshold adjustment learned from true and false positive feedback",
        enabled=False,
    ),
    _feature(
        "feature.fewshot_examples",
        "Per-camera confirmed and rejected example events attached to the camera VLM prompt",
        enabled=False,
    ),
    _feature(
        "feature.nl_triggers",
        "Draft triggers and rules from plain text. Drafts never activate without a confirm step",
        enabled=False,
    ),
    _feature(
        "feature.semantic_search",
        "Embed event descriptions and search them by meaning, per organisation",
        enabled=False,
    ),
    _feature(
        "feature.eval_harness",
        "Labelled evaluation sets per preset with precision, recall and cost per alert",
        enabled=False,
    ),
    _feature(
        "feature.custom_detectors",
        "Few-shot custom detectors from examples, offered as a tenant preset after evaluation",
        enabled=False,
    ),
    _feature(
        "feature.incidents",
        "Incidents, time-ordered incident timelines and suggested summaries, per organisation",
        enabled=False,
    ),
    _feature(
        "feature.alarm_monitoring",
        "Forward human-verified alerts to a licensed monitoring service (not a monitoring center)",
        enabled=False,
    ),
    _feature(
        "feature.metrics",
        "Prometheus metrics at /metrics (also needs METRICS_TOKEN or METRICS_ALLOWED_NETWORKS)",
        enabled=False,
    ),
    _feature(
        "feature.tracing",
        "OpenTelemetry spans (also needs OTEL_EXPORTER_OTLP_ENDPOINT and the tracing extra)",
        enabled=False,
    ),
    _feature(
        "feature.consent_notices",
        "Recording consent and signage warnings when adding cameras",
        enabled=True,
    ),
    _ui("ui.nav.devices", "Devices entry in the main navigation"),
    _ui("ui.nav.rules", "Rules entry in the main navigation"),
    _ui("ui.dashboard.stats", "Dashboard statistics cards"),
    _ui("ui.dashboard.recent_events", "Dashboard recent events list"),
    _ui("ui.events.feed", "Events feed page"),
    _feature(
        "feature.impersonation",
        "Platform admin impersonation: 15 minute read-only support sessions, audited",
        enabled=False,
    ),
    _feature(
        "feature.admin_csv_export",
        "Audited CSV export of admin console views",
        enabled=False,
    ),
    _feature(
        "feature.admin_activity_views",
        "Per-area admin activity views with disable and revoke actions",
        enabled=False,
    ),
    _feature(
        "feature.breached_password_check",
        "Reject passwords found in the offline breached-password list",
        enabled=False,
    ),
    _ui("ui.cameras.page", "Cameras page"),
    _ui("ui.triggers.page", "Triggers page"),
    FlagDefault(
        "kill.relay_commands",
        "kill_switch",
        "Emergency stop for all relay commands",
        True,
        True,
    ),
    FlagDefault("kill.ota", "kill_switch", "Emergency stop for firmware updates", True, True),
    FlagDefault(
        "kill.alarm_forwarding",
        "kill_switch",
        "Emergency stop for forwarding alerts to monitoring services",
        True,
        True,
    ),
)

_DEFAULTS_BY_KEY = {d.key: d for d in DEFAULT_FLAGS}


def bucket(key: str, user_id: str) -> int:
    """Stable 0..99 bucket for a (flag, user) pair."""
    digest = hashlib.sha256(f"{key}:{user_id}".encode()).digest()
    return int.from_bytes(digest[:4], "big") % 100


@dataclass(frozen=True, slots=True)
class EvalContext:
    user_id: str | None = None
    org_id: str | None = None
    plan: str | None = None


@dataclass(slots=True)
class _Snapshot:
    taken: float
    flags: dict[str, FeatureFlag] = field(default_factory=dict)
    rules: dict[str, list[FeatureFlagRule]] = field(default_factory=dict)


def _passes_rollout(key: str, percent: int, ctx: EvalContext) -> bool:
    if percent >= 100:
        return True
    if percent <= 0 or ctx.user_id is None:
        return False
    return bucket(key, ctx.user_id) < percent


def _decide(
    key: str,
    flag: FeatureFlag | None,
    rules: list[FeatureFlagRule],
    ctx: EvalContext,
) -> bool:
    default = _DEFAULTS_BY_KEY.get(key)
    if flag is None:
        return default.enabled if default else False

    if flag.kind == "kill_switch" and not flag.enabled:
        return False

    scoped = {
        "user": ctx.user_id,
        "org": ctx.org_id,
        "plan": ctx.plan,
    }
    for scope in SCOPES:
        ref = scoped[scope]
        if ref is None:
            continue
        rule = next((r for r in rules if r.scope == scope and r.scope_ref == ref), None)
        if rule is not None:
            return rule.enabled and _passes_rollout(key, rule.rollout_percent, ctx)

    return flag.enabled and _passes_rollout(key, flag.rollout_percent, ctx)


class FlagService:
    """Per-app evaluator with a short-lived snapshot cache."""

    def __init__(self, ttl: float = CACHE_TTL_SECONDS) -> None:
        self._ttl = ttl
        self._snapshot: _Snapshot | None = None

    def invalidate(self) -> None:
        self._snapshot = None

    async def _load(self, session: AsyncSession) -> _Snapshot:
        snap = self._snapshot
        if snap is not None and time.monotonic() - snap.taken < self._ttl:
            return snap

        flags = (await session.execute(sa.select(FeatureFlag))).scalars().all()
        rules = (await session.execute(sa.select(FeatureFlagRule))).scalars().all()
        snap = _Snapshot(taken=time.monotonic())
        for flag in flags:
            # Detach-safe copies: the snapshot outlives the request session.
            snap.flags[flag.key] = FeatureFlag(
                key=flag.key,
                kind=flag.kind,
                description=flag.description,
                enabled=flag.enabled,
                critical=flag.critical,
                rollout_percent=flag.rollout_percent,
            )
        for rule in rules:
            snap.rules.setdefault(rule.flag_key, []).append(
                FeatureFlagRule(
                    id=rule.id,
                    flag_key=rule.flag_key,
                    scope=rule.scope,
                    scope_ref=rule.scope_ref,
                    enabled=rule.enabled,
                    rollout_percent=rule.rollout_percent,
                )
            )
        self._snapshot = snap
        return snap

    async def is_enabled(self, session: AsyncSession, key: str, ctx: EvalContext) -> bool:
        snap = await self._load(session)
        return _decide(key, snap.flags.get(key), snap.rules.get(key, []), ctx)

    async def is_enabled_uncached(self, session: AsyncSession, key: str, ctx: EvalContext) -> bool:
        """Evaluate one flag from the database, bypassing the snapshot.

        For emergency switches where waiting out the cache TTL on other replicas is not
        acceptable. Costs two small indexed queries per call.
        """
        row = (
            await session.execute(sa.select(FeatureFlag).where(FeatureFlag.key == key))
        ).scalar_one_or_none()
        rules = (
            (
                await session.execute(
                    sa.select(FeatureFlagRule).where(FeatureFlagRule.flag_key == key)
                )
            )
            .scalars()
            .all()
        )
        return _decide(key, row, list(rules), ctx)

    async def evaluate_all(self, session: AsyncSession, ctx: EvalContext) -> dict[str, bool]:
        """Resolved key to boolean map. Never exposes rules."""
        snap = await self._load(session)
        keys = set(snap.flags) | set(_DEFAULTS_BY_KEY)
        return {k: _decide(k, snap.flags.get(k), snap.rules.get(k, []), ctx) for k in sorted(keys)}


async def ensure_defaults(session: AsyncSession) -> int:
    """Insert any code-defined flag missing from the database. Idempotent."""
    existing = set((await session.execute(sa.select(FeatureFlag.key))).scalars().all())
    created = 0
    for default in DEFAULT_FLAGS:
        if default.key in existing:
            continue
        session.add(
            FeatureFlag(
                key=default.key,
                kind=default.kind,
                description=default.description,
                enabled=default.enabled,
                critical=default.critical,
            )
        )
        created += 1
    if created:
        await session.flush()
    return created
