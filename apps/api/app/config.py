"""Settings, validated at import.

Fail fast and loudly: a missing CREDENTIAL_ENCRYPTION_KEY discovered when the first camera is
added is far worse than a refusal to start.
"""

from __future__ import annotations

import ipaddress
import re
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

MEDIAMTX_SECRET_MIN_LENGTH = 32
HEX_64 = re.compile(r"^[0-9a-fA-F]{64}$")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=("../../.env", ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    ENVIRONMENT: Literal["development", "test", "production"] = "development"
    LOG_LEVEL: str = "info"
    API_PORT: int = 4000

    # ---------------- data stores ----------------
    DATABASE_URL: str = "postgresql+asyncpg://visionpilot:visionpilot@localhost:5432/visionpilot"
    REDIS_URL: str = "redis://localhost:6379"
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 5
    DB_ECHO: bool = False

    # ---------------- auth ----------------
    JWT_SECRET: str = Field(min_length=32)
    JWT_ALGORITHM: str = "HS256"
    JWT_ACCESS_TTL_SECONDS: int = 900  # 15 minutes
    JWT_REFRESH_TTL_SECONDS: int = 2_592_000  # 30 days
    #: A just-rotated refresh token presented again within this many seconds is treated as a
    #: benign race (two tabs share the cookie) and answered with a new token in the same family
    #: instead of revoking the family. 0 turns the leeway off.
    REFRESH_REUSE_GRACE_SECONDS: int = 10

    #: AES-256-GCM key for camera credentials. Rotating it makes every stored stream URL
    #: undecryptable, so it is effectively permanent once cameras exist.
    CREDENTIAL_ENCRYPTION_KEY: str
    #: Id stamped on new ciphertexts. Change it together with CREDENTIAL_ENCRYPTION_KEY when
    #: rotating, and list the old key in CREDENTIAL_ENCRYPTION_RETIRED_KEYS.
    CREDENTIAL_ENCRYPTION_KEY_ID: str = "k1"
    #: Retired keys that can still decrypt, as ``id:hex,id:hex``. Remove an entry once
    #: ``reencrypt_secret`` has rewritten every row that used it.
    CREDENTIAL_ENCRYPTION_RETIRED_KEYS: str = ""
    #: Offline breached-password list: a text file with one SHA-1 hex digest per line
    #: (optionally ``HASH:count``), e.g. a Have I Been Pwned download. Empty disables the check.
    BREACHED_PASSWORD_FILE: str = ""
    #: Serve Socket.IO through Redis so several API replicas share rooms. Off by default.
    REALTIME_REDIS_ADAPTER: bool = False
    #: Impersonation session length, hard capped at 30 minutes.
    IMPERSONATION_TTL_SECONDS: Annotated[int, Field(ge=60, le=1800)] = 900

    # ---------------- object storage ----------------
    S3_ENDPOINT: str = "http://localhost:9000"
    S3_REGION: str = "auto"
    S3_BUCKET: str = "visionpilot-media"
    S3_ACCESS_KEY_ID: str = "visionpilot"
    S3_SECRET_ACCESS_KEY: str = "visionpilot"

    # ---------------- notifications ----------------
    #: Dry run by default so a misconfigured deploy cannot spam real people.
    NOTIFICATIONS_DRY_RUN: bool = True
    RESEND_API_KEY: str = ""
    ALERT_FROM_EMAIL: str = ""
    TWILIO_ACCOUNT_SID: str = ""
    TWILIO_AUTH_TOKEN: str = ""
    TWILIO_FROM_NUMBER: str = ""

    # ---------------- web push (feature.push) ----------------
    #: VAPID key pair. Generate with ``python -m visionpilot_core.webpush``. Empty disables push.
    VAPID_PRIVATE_KEY: str = ""
    VAPID_SUBJECT: str = "mailto:admin@example.com"

    # ---------------- voice (feature.voice) ----------------
    #: The handler also needs the VOICE_REGISTRATION_CONFIRMED environment variable set to
    #: ``true`` outside dry run (operator declaration that the sending number is registered).
    VOICE_MAX_CALLS_PER_HOUR: Annotated[int, Field(ge=1)] = 10
    VOICE_MONTHLY_CAP: Annotated[int, Field(ge=1)] = 100

    # ---------------- camera health (feature.camera_offline_alerts) ----------------
    #: No frame for this long marks a camera offline and raises an alert.
    CAMERA_OFFLINE_SECONDS: Annotated[int, Field(ge=30)] = 180

    # ---------------- connection test (feature.connection_test) ----------------
    FFMPEG_BINARY: str = "ffmpeg"
    FFPROBE_BINARY: str = "ffprobe"

    # ---------------- billing (feature.billing) ----------------
    #: ``fake`` is for development and tests. ``stripe`` talks to Stripe Checkout and the portal.
    BILLING_PROVIDER: str = "fake"
    #: Processor secret API key. Server side only; never returned or logged.
    BILLING_API_KEY: str = ""
    #: Shared secret the processor signs webhooks with.
    BILLING_WEBHOOK_SECRET: str = ""
    #: Where hosted pages send the customer afterwards. Must be an https URL of this product.
    BILLING_RETURN_URL: str = "http://localhost:3000/settings/usage"
    #: Webhook timestamps older than this are rejected (replay window).
    BILLING_WEBHOOK_TOLERANCE_SECONDS: Annotated[int, Field(ge=30)] = 300

    # ---------------- metering (feature.metering) ----------------
    #: Counters are buffered and written in one batch per interval, not per frame.
    METER_FLUSH_SECONDS: Annotated[int, Field(ge=1)] = 10
    #: ``memory`` buffers in the API process, ``redis`` buffers in Redis so replicas share it.
    METER_BUFFER: str = "memory"

    # ---------------- public API, webhooks, export and deletion ----------------
    #: Webhook delivery gives up after this many attempts (backoff schedule in services/webhooks).
    WEBHOOK_MAX_ATTEMPTS: Annotated[int, Field(ge=1, le=12)] = 6
    #: Deliveries one endpoint takes per sweep unless its plan overrides it. Bounded again by
    #: ``WEBHOOK_ROWS_HARD_MAX`` in services/planlimits.
    WEBHOOK_ROWS_PER_ENDPOINT: Annotated[int, Field(ge=1, le=50)] = 5
    WEBHOOK_TIMEOUT_SECONDS: Annotated[float, Field(ge=1, le=30)] = 8.0
    #: An endpoint is switched off after this many failed deliveries in a row.
    WEBHOOK_DISABLE_AFTER_FAILURES: Annotated[int, Field(ge=5)] = 50
    WEBHOOK_LOG_RETENTION_DAYS: Annotated[int, Field(ge=1)] = 30
    #: Incident summarizer. ``template`` is built in, deterministic and offline. Any other value
    #: is refused at use time until a model-backed provider is implemented.
    INCIDENT_SUMMARY_PROVIDER: str = "template"
    #: Alarm-monitoring forwards are tried this many times before they are marked failed.
    ALARM_FORWARD_MAX_ATTEMPTS: Annotated[int, Field(ge=1, le=12)] = 5
    #: Delivered and failed forward records are deleted after this many days (held orgs excepted).
    ALARM_FORWARD_RETENTION_DAYS: Annotated[int, Field(ge=1)] = 365
    #: Closed incidents (and their summaries) are deleted after this many days (held orgs excepted).
    INCIDENT_RETENTION_DAYS: Annotated[int, Field(ge=1)] = 730
    #: Per-call model cost rows older than this are deleted daily (the margin report is monthly).
    COST_RETENTION_DAYS: Annotated[int, Field(ge=31)] = 400
    #: How long an export package and the links to it stay valid.
    EXPORT_PACKAGE_TTL_HOURS: Annotated[int, Field(ge=1)] = 168
    EXPORT_URL_TTL_SECONDS: Annotated[int, Field(ge=60, le=86400)] = 900
    #: Media files above this total are listed in the manifest but not copied into the package.
    EXPORT_MAX_MEDIA_BYTES: Annotated[int, Field(ge=0)] = 2_000_000_000
    #: Days between a deletion request and the hard delete. Minimum 1 (one chance to cancel).
    DELETION_GRACE_DAYS: Annotated[int, Field(ge=1)] = 14

    # ---------------- pipeline ----------------
    CLIP_PRE_SECONDS: Annotated[float, Field(ge=0, le=30)] = 5.0
    CLIP_POST_SECONDS: Annotated[float, Field(ge=0, le=30)] = 5.0

    #: Set false on a replica that should serve HTTP only. Lets the stream consumers and cron
    #: sweeps be scaled separately from the API once traffic justifies it.
    RUN_BACKGROUND_WORKERS: bool = True

    # ---------------- account email (invites, password reset, verification) ----------------
    #: ``console`` logs the message (development only; production logs a suppression notice).
    #: ``smtp`` sends through the SMTP_* settings below.
    EMAIL_BACKEND: Literal["console", "smtp"] = "console"
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USERNAME: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_STARTTLS: bool = True
    #: From address for account email. Falls back to ALERT_FROM_EMAIL when empty.
    ACCOUNT_FROM_EMAIL: str = ""

    # ---------------- account tokens ----------------
    INVITE_TTL_SECONDS: int = 7 * 24 * 3600
    PASSWORD_RESET_TTL_SECONDS: int = 30 * 60
    EMAIL_VERIFY_TTL_SECONDS: int = 24 * 3600
    #: Short-lived, single-use ticket the browser trades for a Socket.IO connection.
    WS_TICKET_TTL_SECONDS: int = 30
    #: Issuer label shown in authenticator apps.
    TOTP_ISSUER: str = "VisionPilot"

    # ---------------- web ----------------
    WEB_BASE_URL: str = "http://localhost:3000"
    CORS_ORIGINS: list[str] = Field(default_factory=lambda: ["http://localhost:3000"])

    # ---------------- devices ----------------
    #: Broker the API connects to as the platform service, for example
    #: ``mqtts://mosquitto:8883``. Empty disables the MQTT bridge and own-relay commands.
    MQTT_URL: str = ""
    MQTT_USERNAME: str = "vp_platform"
    MQTT_PASSWORD: str = ""
    #: CA bundle used to validate the broker certificate.
    MQTT_CA_FILE: str = ""
    #: Address handed to devices at provisioning (may differ from the internal one).
    MQTT_PUBLIC_URL: str = ""
    #: Directory the broker reads ``passwd``, ``acl`` and ``crl.pem`` from. Set on every API
    #: replica that can write the broker's config volume (a shared lease runs one sync at a
    #: time). Empty disables automatic broker sync on this replica.
    MQTT_SYNC_DIR: str = ""
    #: Command (argument list, run without a shell) that makes the broker reload its files,
    #: for example ``["docker", "kill", "-s", "HUP", "mosquitto"]``.
    MQTT_RELOAD_COMMAND: list[str] = Field(default_factory=list)
    #: Rewrite and verify the files at least this often even with no claim, rotate or revoke.
    MQTT_SYNC_RECONCILE_SECONDS: int = 60
    #: Argument list that closes one client's live broker connection, with ``{client_id}``
    #: substituted: a script that calls EMQX's kick API (``DELETE /api/v5/clients/{id}``), or
    #: ``mosquitto_ctrl ... dynsec disableClient`` only if clients live in the dynamic-security
    #: plugin. dynsec does not know clients from the ``passwd`` file (the command fails and the
    #: sync retries), and ``disableClient`` persists, so it also blocks a rotated credential until
    #: re-enabled. Empty means revoked devices stay connected until they next reconnect (the
    #: platform still ignores their signed messages).
    MQTT_DISCONNECT_COMMAND: list[str] = Field(default_factory=list)
    #: CA that signs per-device client certificates and the broker's CRL. Keep it separate from
    #: the CA of the broker's server certificate. Empty disables certificate issuing.
    DEVICE_CA_CERT_FILE: str = ""
    DEVICE_CA_KEY_FILE: str = ""
    DEVICE_COMMAND_TTL_SECONDS: int = 30
    #: How long a trigger waits for a device ack before the command counts as failed.
    DEVICE_ACK_TIMEOUT_SECONDS: float = 10.0
    DEVICE_HEARTBEAT_SECONDS: int = 60
    #: A device is offline after this many missed heartbeats.
    DEVICE_MISSED_HEARTBEATS: int = 3
    DEVICE_PROVISIONING_TTL_SECONDS: int = 86_400
    #: Ed25519 seed (64 hex) that signs firmware manifests. Empty disables release signing.
    #: Keep it in a secret store, ideally an HSM or KMS, and never in the repository. It is a
    #: different key from the per-device command keys.
    OTA_SIGNING_KEY: str = ""
    #: Id of that key as devices know it (the manifest names it in ``kid``).
    OTA_KEY_ID: str = "ota1"

    # ---------------- browser cameras (MediaMTX) ----------------
    #: Internal RTSP base the ingest workers read from. Not exposed publicly.
    MEDIAMTX_RTSP_URL: str = "rtsp://mediamtx:8554"
    #: Public WHIP base the browser publishes to, e.g. https://media.example.com
    MEDIAMTX_WHIP_URL: str = ""
    #: MediaMTX control API, used to kick a publisher on Stop. Optional.
    MEDIAMTX_API_URL: str = ""
    #: Credentials the ingest workers present when reading. Empty disables browser cameras.
    MEDIAMTX_READ_USER: str = "ingest"
    MEDIAMTX_READ_PASSWORD: str = ""
    #: Credentials the API presents to the MediaMTX control API.
    MEDIAMTX_API_USER: str = "api"
    MEDIAMTX_API_PASSWORD: str = ""
    #: Shared secret MediaMTX appends to the auth hook URL. Empty disables the hook.
    MEDIAMTX_HOOK_SECRET: str = ""
    #: The hook secret is read from the ``X-Hook-Secret`` header or HTTP Basic password. The
    #: query string (``?secret=``) lands in access logs, so it is refused unless this is true.
    MEDIAMTX_HOOK_ALLOW_QUERY_SECRET: bool = False
    PUBLISH_TOKEN_TTL_SECONDS: int = 60
    #: Follow-up WHIP requests (ICE trickle, teardown) may reuse a just-consumed token from the
    #: same address for this long.
    PUBLISH_TOKEN_GRACE_SECONDS: int = 30

    #: Host suffixes accepted for Web Push endpoints (comma separated). A host matches when it
    #: equals a suffix or ends with ".<suffix>".
    PUSH_ENDPOINT_HOST_SUFFIXES: str = (
        "fcm.googleapis.com,updates.push.services.mozilla.com,web.push.apple.com,notify.windows.com"
    )

    # ---------------- egress policy ----------------
    #: Set when the deployment denies the API container direct outbound traffic (Kubernetes
    #: NetworkPolicy or compose internal network, see deploy/). Camera connection tests then
    #: go through ``EGRESS_PROXY_URL`` and nothing else, and startup refuses to run if the
    #: network still allows a direct connection to ``EGRESS_CANARY``.
    EGRESS_POLICY_ENFORCED: bool = False
    #: Shared egress proxy (``python -m visionpilot_core.egress_proxy``), e.g.
    #: ``http://visionpilot-egress-proxy:3128``. Required when the policy is enforced.
    EGRESS_PROXY_URL: str = ""
    #: ``host:port`` that must be unreachable directly when the policy is enforced.
    EGRESS_CANARY: str = "1.1.1.1:443"

    # ---------------- hardening ----------------
    #: Largest accepted request body. Larger requests get 413.
    MAX_REQUEST_BYTES: int = 1_000_000
    RATE_LIMIT_ENABLED: bool = True
    RATE_LIMIT_AUTH_PER_MINUTE: int = 20
    RATE_LIMIT_WRITE_PER_MINUTE: int = 300
    #: ``redis`` shares limits across replicas and makes auth routes fail closed when Redis is
    #: down. ``memory`` is per process and only suits single-replica development.
    RATE_LIMIT_BACKEND: Literal["redis", "memory"] = "redis"
    #: Proxy addresses or CIDRs whose X-Forwarded-For is believed. Empty means the header is
    #: ignored and the socket peer is the client IP.
    TRUSTED_PROXIES: list[str] = Field(default_factory=list)
    #: ``GET /metrics`` (behind ``feature.metrics``) answers only a bearer token equal to this
    #: value, or a client inside ``METRICS_ALLOWED_NETWORKS``. With neither set it answers 403.
    METRICS_TOKEN: str = ""
    METRICS_ALLOWED_NETWORKS: list[str] = Field(default_factory=list)
    #: Embedding provider for semantic search. ``hash`` is built in, deterministic and needs no
    #: network or key. Any other value is refused at use time until a provider is implemented.
    EMBEDDING_PROVIDER: str = "hash"
    #: Cost of one stored embedding in millionths of a US dollar, used by the admin AI view and
    #: the per-org AI spend cap. Zero for the built-in hash provider.
    EMBEDDING_COST_MICROS: Annotated[int, Field(ge=0)] = 0
    #: Judge behind the evaluation harness. ``keyword`` is built in, deterministic and offline.
    #: Any other value is refused at use time until a model-backed judge is implemented.
    EVAL_PROVIDER: str = "keyword"
    #: Stored evaluation run results are deleted after this many days (held orgs excepted).
    EVAL_RUN_RETENTION_DAYS: Annotated[int, Field(ge=1)] = 180
    #: Failed logins for one account from one client IP before that pair is throttled. The
    #: wait is progressive: the pair waits ``LOGIN_LOCKOUT_BASE_SECONDS`` after this many
    #: failures, 15 times as long after twice as many, and ``LOGIN_LOCKOUT_MAX_SECONDS`` after
    #: three times as many. Failures from other IPs never throttle this pair, so a third party
    #: cannot lock a victim out.
    LOGIN_LOCKOUT_THRESHOLD: int = 5
    LOGIN_LOCKOUT_BASE_SECONDS: int = 60
    LOGIN_LOCKOUT_MAX_SECONDS: int = 1800
    #: Failed logins from one client IP (any account) in ``LOGIN_IP_FAIL_WINDOW_SECONDS`` before
    #: that IP is refused. Bounds credential stuffing from a single source.
    LOGIN_IP_FAIL_LIMIT: int = 30
    LOGIN_IP_FAIL_WINDOW_SECONDS: int = 900
    #: Failures against one account from all IPs in the same window that call for a step-up
    #: challenge. With no verifier configured, clients that are already failing are refused and
    #: a client with a clean record for that account can still try.
    LOGIN_ACCOUNT_STEPUP_THRESHOLD: int = 20
    #: Step-up (CAPTCHA) provider: ``none`` or ``turnstile`` (Cloudflare Turnstile siteverify).
    LOGIN_STEPUP_PROVIDER: Literal["none", "turnstile"] = "none"
    LOGIN_STEPUP_SECRET: str = ""

    @field_validator("CORS_ORIGINS")
    @classmethod
    def _no_wildcard_origin(cls, value: list[str]) -> list[str]:
        """Credentialed CORS with ``*`` would let any site call the API as the user."""
        if any(origin.strip() == "*" for origin in value):
            raise ValueError("CORS_ORIGINS must list explicit origins, not '*'")
        return value

    @field_validator("MEDIAMTX_READ_PASSWORD", "MEDIAMTX_API_PASSWORD", "MEDIAMTX_HOOK_SECRET")
    @classmethod
    def _media_secret_strength(cls, value: str) -> str:
        if value and len(value) < MEDIAMTX_SECRET_MIN_LENGTH:
            raise ValueError(f"must be empty or at least {MEDIAMTX_SECRET_MIN_LENGTH} characters")
        return value

    @field_validator("METRICS_ALLOWED_NETWORKS")
    @classmethod
    def _metrics_networks_are_specific(cls, value: list[str]) -> list[str]:
        for entry in value:
            text = entry.strip()
            if not text:
                continue
            try:
                network = ipaddress.ip_network(text, strict=False)
            except ValueError as exc:
                raise ValueError(
                    f"METRICS_ALLOWED_NETWORKS entry {text!r} is not an address or CIDR"
                ) from exc
            if network.prefixlen == 0:
                raise ValueError("METRICS_ALLOWED_NETWORKS must not allow every address")
        return value

    @field_validator("TRUSTED_PROXIES")
    @classmethod
    def _proxies_are_specific(cls, value: list[str]) -> list[str]:
        """Trusting every address would let any client forge ``X-Forwarded-For``."""
        for entry in value:
            text = entry.strip()
            if not text:
                continue
            try:
                network = ipaddress.ip_network(text, strict=False)
            except ValueError as exc:
                raise ValueError(
                    f"TRUSTED_PROXIES entry {text!r} is not an address or CIDR"
                ) from exc
            if network.prefixlen == 0:
                raise ValueError("TRUSTED_PROXIES must not trust every address (0.0.0.0/0 or ::/0)")
        return value

    @field_validator("CREDENTIAL_ENCRYPTION_KEY")
    @classmethod
    def _validate_encryption_key(cls, value: str) -> str:
        if not HEX_64.match(value):
            raise ValueError(
                "must be 64 hex characters — generate with: "
                'python -c "import secrets; print(secrets.token_hex(32))"'
            )
        return value

    @field_validator("OTA_SIGNING_KEY")
    @classmethod
    def _validate_ota_key(cls, value: str) -> str:
        if value and not HEX_64.match(value):
            raise ValueError("must be empty or 64 hex characters (an Ed25519 seed)")
        return value

    @field_validator("DATABASE_URL")
    @classmethod
    def _require_async_driver(cls, value: str) -> str:
        """Catch the sync-driver mistake at boot.

        A plain ``postgresql://`` URL fails deep inside the first query with an opaque
        greenlet error, which is a miserable thing to debug.
        """
        if value.startswith("postgresql://"):
            return value.replace("postgresql://", "postgresql+asyncpg://", 1)
        return value

    @model_validator(mode="after")
    def _no_fake_billing_in_production(self) -> Settings:
        if self.ENVIRONMENT == "production" and self.BILLING_PROVIDER == "fake":
            raise ValueError("BILLING_PROVIDER=fake is not allowed when ENVIRONMENT=production")
        return self

    @model_validator(mode="after")
    def _egress_policy_needs_proxy(self) -> Settings:
        if self.EGRESS_POLICY_ENFORCED:
            from .services.egress_policy import EgressPolicyError, validate_proxy_url

            try:
                validate_proxy_url(self.EGRESS_PROXY_URL)
            except EgressPolicyError as exc:
                raise ValueError(str(exc)) from exc
        return self

    @property
    def is_production(self) -> bool:
        return self.ENVIRONMENT == "production"


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
