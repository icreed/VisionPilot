"""Deterministic provider for tests and local development. Contacts nothing."""

from __future__ import annotations

import json
import secrets
from collections.abc import Mapping
from datetime import UTC, datetime

from .base import (
    HostedSession,
    SignatureError,
    WebhookEvent,
    check_signature,
    sign,
)

HEADER = "x-fake-signature"  # "t=<unix>,v1=<hex>"


class FakeBillingProvider:
    name = "fake"

    def __init__(self, webhook_secret: str, tolerance_seconds: int = 300) -> None:
        self.webhook_secret = webhook_secret
        self.tolerance_seconds = tolerance_seconds
        self.checkouts: list[dict] = []
        self.portals: list[dict] = []

    async def create_checkout_session(
        self,
        *,
        org_id: str,
        plan_key: str,
        price_id: str,
        customer_id: str | None,
        success_url: str,
        cancel_url: str,
    ) -> HostedSession:
        session_id = f"fcs_{secrets.token_hex(6)}"
        self.checkouts.append(
            {"id": session_id, "org_id": org_id, "plan_key": plan_key, "price_id": price_id}
        )
        return HostedSession(session_id, f"https://billing.fake.invalid/checkout/{session_id}")

    async def create_portal_session(self, *, customer_id: str, return_url: str) -> HostedSession:
        session_id = f"fps_{secrets.token_hex(6)}"
        self.portals.append({"id": session_id, "customer_id": customer_id})
        return HostedSession(session_id, f"https://billing.fake.invalid/portal/{session_id}")

    def verify_webhook(self, payload: bytes, headers: Mapping[str, str]) -> WebhookEvent:
        raw = headers.get(HEADER, "")
        parts = dict(p.split("=", 1) for p in raw.split(",") if "=" in p)
        try:
            timestamp = int(parts["t"])
        except (KeyError, ValueError):
            raise SignatureError("missing or malformed signature header") from None
        check_signature(
            self.webhook_secret,
            timestamp,
            [parts.get("v1", "")],
            payload,
            self.tolerance_seconds,
        )
        try:
            data = json.loads(payload)
            return WebhookEvent(
                id=str(data["id"]),
                type=str(data["type"]),
                kind=str(data["kind"]),
                created=datetime.fromtimestamp(int(data["created"]), UTC),
                org_id=data.get("org_id"),
                plan_key=data.get("plan_key"),
                customer_id=data.get("customer_id"),
                subscription_id=data.get("subscription_id"),
                current_period_end=(
                    datetime.fromtimestamp(int(data["current_period_end"]), UTC)
                    if data.get("current_period_end")
                    else None
                ),
            )
        except (KeyError, ValueError, TypeError):
            raise SignatureError("malformed event body") from None


def signed_headers(secret: str, payload: bytes, timestamp: int) -> dict[str, str]:
    """Headers for a webhook request, computed locally. Used by tests."""
    return {HEADER: f"t={timestamp},v1={sign(secret, timestamp, payload)}"}
