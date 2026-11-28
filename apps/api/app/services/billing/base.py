"""Provider interface and the normalised webhook event."""

from __future__ import annotations

import hashlib
import hmac
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


class BillingError(Exception):
    """Base class for billing failures."""


class SignatureError(BillingError):
    """The webhook signature is missing, malformed, stale or wrong."""


class BillingUnavailable(BillingError):
    """The provider is not configured, or the processor could not be reached."""


@dataclass(frozen=True, slots=True)
class HostedSession:
    """A processor-hosted page the browser is redirected to."""

    id: str
    url: str


@dataclass(frozen=True, slots=True)
class WebhookEvent:
    """What the plan state needs from a processor event, whatever the processor.

    ``kind`` is one of ``subscription.active``, ``subscription.past_due``,
    ``subscription.canceled`` or ``ignored``. ``created`` is the processor's timestamp, used to
    drop events that arrive out of order.
    """

    id: str
    type: str
    kind: str
    created: datetime
    org_id: str | None = None
    plan_key: str | None = None
    customer_id: str | None = None
    subscription_id: str | None = None
    current_period_end: datetime | None = None


class BillingProvider(Protocol):
    name: str

    async def create_checkout_session(
        self,
        *,
        org_id: str,
        plan_key: str,
        price_id: str,
        customer_id: str | None,
        success_url: str,
        cancel_url: str,
    ) -> HostedSession: ...

    async def create_portal_session(
        self, *, customer_id: str, return_url: str
    ) -> HostedSession: ...

    def verify_webhook(self, payload: bytes, headers: Mapping[str, str]) -> WebhookEvent:
        """Check the signature, then parse. Raises ``SignatureError`` before reading the body."""
        ...


def sign(secret: str, timestamp: int, payload: bytes) -> str:
    """HMAC-SHA256 over ``"{timestamp}.{payload}"``, hex encoded. The scheme Stripe uses."""
    message = str(timestamp).encode() + b"." + payload
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def check_signature(
    secret: str,
    timestamp: int,
    candidates: list[str],
    payload: bytes,
    tolerance_seconds: int,
    now: float | None = None,
) -> None:
    if not secret:
        raise SignatureError("webhook secret is not configured")
    if abs((now if now is not None else time.time()) - timestamp) > tolerance_seconds:
        raise SignatureError("timestamp outside tolerance")
    expected = sign(secret, timestamp, payload)
    if not any(hmac.compare_digest(expected, c) for c in candidates):
        raise SignatureError("signature mismatch")
