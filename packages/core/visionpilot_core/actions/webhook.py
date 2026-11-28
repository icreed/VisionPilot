"""Call a customer's webhook with the event payload.

Safety and reliability, in the order they apply:

- The URL must be https without credentials (checked when the config is saved). The runtime's
  sender runs the full SSRF guard at send time: DNS is resolved once, every answer must be
  public, the connection goes to the vetted address, redirects are refused. A refused target is
  a permanent failure.
- Each request is signed: ``X-VisionPilot-Signature: t=<unix>,v1=<hex hmac-sha256(t.body)>``.
  The receiver should reject old timestamps. Without a secret the request is unsigned.
- ``Idempotency-Key`` is derived from (event, trigger, target) and is identical on every
  retry, so a receiver that already processed an attempt whose response was lost can ignore it.
- A per-host circuit breaker stops a dead endpoint from absorbing every retry. It is in memory
  per process, so each replica learns on its own. While open, deliveries fail as retryable and
  the orchestrator's own backoff spaces them out.
"""

from __future__ import annotations

import builtins
import hashlib
import hmac
import json
import logging
import os
import time
from collections.abc import Callable
from typing import Any, ClassVar
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, field_validator

from ..devices.adapters import HttpRequest, UnsafeTarget
from ..enums import ActionTier, ActionType
from ..schema import CamelModel
from .base import ActionContext, ActionHandler, ActionResult, is_retryable_status
from .runtime import FLAG_WEBHOOKS, get_action_runtime

log = logging.getLogger(__name__)

SIGNATURE_HEADER = "X-VisionPilot-Signature"
IDEMPOTENCY_HEADER = "Idempotency-Key"
TIMEOUT_SECONDS = 10.0

BREAKER_THRESHOLD = 5
BREAKER_BASE_OPEN_SECONDS = 30.0
BREAKER_MAX_OPEN_SECONDS = 900.0


class WebhookConfig(CamelModel):
    url: str = Field(
        min_length=8,
        max_length=2000,
        description="HTTPS endpoint that receives a JSON POST. Private addresses are refused.",
    )
    signing_secret: str | None = Field(
        default=None,
        min_length=16,
        max_length=128,
        description=(
            "Used to sign each request so you can verify it came from VisionPilot. Visible to "
            "everyone in your organisation who can open this rule."
        ),
    )

    @field_validator("signing_secret", mode="before")
    @classmethod
    def _blank_is_unset(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("url")
    @classmethod
    def _https_only(cls, value: str) -> str:
        value = value.strip()
        try:
            parts = urlsplit(value)
            parts.port  # noqa: B018 - raises ValueError on a bad port
        except ValueError as exc:
            raise ValueError("not a valid URL") from exc
        if parts.scheme.lower() != "https":
            raise ValueError("must start with https://")
        if not parts.hostname:
            raise ValueError("missing host")
        if parts.username is not None or parts.password is not None or "@" in parts.netloc:
            raise ValueError("credentials in the URL are not allowed")
        return value


class CircuitBreaker:
    """Opens after consecutive failures; the open window doubles on each re-trip."""

    def __init__(
        self,
        threshold: int = BREAKER_THRESHOLD,
        base_open: float = BREAKER_BASE_OPEN_SECONDS,
        max_open: float = BREAKER_MAX_OPEN_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.threshold = threshold
        self.base_open = base_open
        self.max_open = max_open
        self.clock = clock
        self._failures: dict[str, int] = {}
        self._trips: dict[str, int] = {}
        self._open_until: dict[str, float] = {}

    def allow(self, key: str) -> bool:
        """True when a request may go out. After the window one probe is let through."""
        until = self._open_until.get(key)
        if until is None:
            return True
        if self.clock() >= until:
            del self._open_until[key]
            # Half open: a single failure re-opens immediately.
            self._failures[key] = self.threshold - 1
            return True
        return False

    def retry_in(self, key: str) -> float:
        return max(0.0, self._open_until.get(key, 0.0) - self.clock())

    def success(self, key: str) -> None:
        self._failures.pop(key, None)
        self._trips.pop(key, None)
        self._open_until.pop(key, None)

    def failure(self, key: str) -> None:
        count = self._failures.get(key, 0) + 1
        self._failures[key] = count
        if count >= self.threshold:
            trips = self._trips.get(key, 0)
            self._trips[key] = trips + 1
            window = min(self.base_open * (2**trips), self.max_open)
            self._open_until[key] = self.clock() + window
            self._failures[key] = 0


#: Process-wide. Tests construct their own via ``WebhookActionHandler(breaker=...)``.
_default_breaker = CircuitBreaker()


def sign(secret: str, timestamp: int, body: bytes) -> str:
    mac = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256)
    return f"t={timestamp},v1={mac.hexdigest()}"


class WebhookActionHandler(ActionHandler):
    type: ClassVar[ActionType] = ActionType.WEBHOOK
    label: ClassVar[str] = "Call a webhook"
    description: ClassVar[str] = (
        "POSTs the event as signed JSON to your own HTTPS endpoint for custom integrations."
    )
    tier: ClassVar[ActionTier] = ActionTier.NOTIFY
    config_model: ClassVar[builtins.type[BaseModel]] = WebhookConfig
    supports_thumbnail: ClassVar[bool] = True  # as a short-lived signed link in the payload
    supports_clip: ClassVar[bool] = True

    def __init__(self, breaker: CircuitBreaker | None = None) -> None:
        self.breaker = breaker or _default_breaker

    def resolve_targets(self, config: WebhookConfig) -> list[str]:
        return [config.url]

    async def execute(
        self,
        ctx: ActionContext,
        config: WebhookConfig,
        target: str,
        *,
        dry_run: bool = False,
    ) -> ActionResult:
        runtime = get_action_runtime()
        if runtime is not None and not await runtime.feature_enabled(ctx.org_id, FLAG_WEBHOOKS):
            return ActionResult(ok=False, error="Webhooks are disabled", retryable=False)

        key = hashlib.sha256(f"{ctx.event_id}:{ctx.trigger_id}:{target}".encode()).hexdigest()
        body = json.dumps(_payload(ctx, key), separators=(",", ":")).encode()

        if dry_run:
            log.info("[webhook:dry-run] POST %s (%d bytes)", _redact(target), len(body))
            return ActionResult(ok=True, provider_message_id=f"dry-run-{ctx.event_id}")
        if runtime is None:
            return ActionResult(
                ok=False, error="Webhook sending is not configured", retryable=False
            )

        host = (urlsplit(target).hostname or "").lower()
        if not self.breaker.allow(host):
            return ActionResult(
                ok=False,
                error=f"Circuit open for {host}; retrying in {int(self.breaker.retry_in(host))}s",
                retryable=True,
            )

        headers = {
            "Content-Type": "application/json",
            "User-Agent": "VisionPilot-Webhook/1",
            IDEMPOTENCY_HEADER: key,
        }
        secret = config.signing_secret or os.getenv("WEBHOOK_SIGNING_SECRET")
        if secret:
            headers[SIGNATURE_HEADER] = sign(secret, int(time.time()), body)

        try:
            response = await runtime.http_send(
                HttpRequest(method="POST", url=target, headers=headers, body=body)
            )
        except UnsafeTarget as exc:
            return ActionResult(ok=False, error=f"Target refused: {exc}", retryable=False)
        except Exception as exc:  # noqa: BLE001 - network, TLS, timeout, oversize
            self.breaker.failure(host)
            return ActionResult(
                ok=False, error=f"{type(exc).__name__}: {exc}"[:300], retryable=True
            )

        if 200 <= response.status < 300:
            self.breaker.success(host)
            return ActionResult(ok=True, provider_message_id=key)

        transient = is_retryable_status(response.status) or response.status == 408
        if transient:
            self.breaker.failure(host)
        else:
            # The endpoint answered, so it is alive. The request itself is the problem.
            self.breaker.success(host)
        reason = "redirects are not followed" if 300 <= response.status < 400 else "rejected"
        return ActionResult(
            ok=False,
            error=f"Webhook returned {response.status} ({reason})",
            retryable=transient,
        )


def _redact(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}{parts.path}"


def _payload(ctx: ActionContext, idempotency_key: str) -> dict[str, Any]:
    return {
        "id": idempotency_key,
        "type": "event.detected",
        "createdAt": ctx.captured_at.isoformat(),
        "event": {
            "id": ctx.event_id,
            "summary": ctx.summary,
            "confidence": ctx.confidence,
            "preset": ctx.preset_label,
            "trigger": {"id": ctx.trigger_id, "name": ctx.trigger_name},
            "source": {
                "id": ctx.source_id,
                "name": ctx.source_name,
                "location": ctx.source_location,
            },
            "url": ctx.event_url,
            "thumbnailUrl": ctx.thumbnail_url,
            "clipUrl": ctx.clip_url,
        },
    }
