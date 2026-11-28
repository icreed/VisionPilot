"""Stripe-shaped adapter.

Creates Checkout and Billing Portal sessions over Stripe's REST API and verifies
``Stripe-Signature`` webhooks (``t=<unix>,v1=<hmac>``, HMAC-SHA256 over ``"{t}.{body}"``).
The HTTP call is injected, so tests run with no network. It has not been run against Stripe
itself; see docs/VERIFICATION.md.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import Any

import httpx

from .base import (
    BillingUnavailable,
    HostedSession,
    SignatureError,
    WebhookEvent,
    check_signature,
)

API_BASE = "https://api.stripe.com/v1"

#: ``post(path, form, idempotency_key)`` returns the decoded JSON object.
Post = Callable[[str, dict[str, str], str | None], Awaitable[dict[str, Any]]]

_ACTIVE = {"active", "trialing"}
_PAST_DUE = {"past_due", "unpaid", "incomplete"}
_CANCELED = {"canceled", "incomplete_expired"}


class StripeAdapter:
    name = "stripe"

    def __init__(
        self,
        api_key: str,
        webhook_secret: str,
        tolerance_seconds: int = 300,
        post: Post | None = None,
    ) -> None:
        self.api_key = api_key
        self.webhook_secret = webhook_secret
        self.tolerance_seconds = tolerance_seconds
        self._post = post or self._http_post

    async def _http_post(
        self, path: str, form: dict[str, str], idempotency_key: str | None
    ) -> dict[str, Any]:
        if not self.api_key:
            raise BillingUnavailable("BILLING_API_KEY is not set")
        headers = {"Authorization": f"Bearer {self.api_key}"}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.post(f"{API_BASE}{path}", data=form, headers=headers)
        except httpx.HTTPError:
            raise BillingUnavailable("could not reach the billing processor") from None
        if response.status_code >= 400:
            raise BillingUnavailable(
                f"billing processor refused the request ({response.status_code})"
            )
        data = response.json()
        if not isinstance(data, dict):
            raise BillingUnavailable("unexpected processor response")
        return data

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
        form = {
            "mode": "subscription",
            "line_items[0][price]": price_id,
            "line_items[0][quantity]": "1",
            "success_url": success_url,
            "cancel_url": cancel_url,
            "client_reference_id": org_id,
            "subscription_data[metadata][org_id]": org_id,
            "subscription_data[metadata][plan_key]": plan_key,
            "metadata[org_id]": org_id,
            "metadata[plan_key]": plan_key,
        }
        if customer_id:
            form["customer"] = customer_id
        data = await self._post("/checkout/sessions", form, None)
        return HostedSession(str(data["id"]), str(data["url"]))

    async def create_portal_session(self, *, customer_id: str, return_url: str) -> HostedSession:
        data = await self._post(
            "/billing_portal/sessions", {"customer": customer_id, "return_url": return_url}, None
        )
        return HostedSession(str(data["id"]), str(data["url"]))

    def verify_webhook(self, payload: bytes, headers: Mapping[str, str]) -> WebhookEvent:
        raw = headers.get("stripe-signature", "")
        timestamp = 0
        candidates: list[str] = []
        for part in raw.split(","):
            key, _, value = part.strip().partition("=")
            if key == "t":
                try:
                    timestamp = int(value)
                except ValueError:
                    raise SignatureError("malformed signature header") from None
            elif key == "v1":
                candidates.append(value)
        if not timestamp or not candidates:
            raise SignatureError("missing or malformed signature header")
        check_signature(self.webhook_secret, timestamp, candidates, payload, self.tolerance_seconds)
        try:
            return parse_event(json.loads(payload))
        except (KeyError, ValueError, TypeError):
            raise SignatureError("malformed event body") from None


def parse_event(event: dict[str, Any]) -> WebhookEvent:
    """Map a Stripe event to the normalised shape. Unhandled types become ``ignored``."""
    kind_in = str(event["type"])
    created = datetime.fromtimestamp(int(event["created"]), UTC)
    obj = event.get("data", {}).get("object", {}) or {}
    base: dict[str, Any] = {"id": str(event["id"]), "type": kind_in, "created": created}

    if kind_in == "checkout.session.completed":
        meta = obj.get("metadata") or {}
        return WebhookEvent(
            kind="subscription.active",
            org_id=obj.get("client_reference_id") or meta.get("org_id"),
            plan_key=meta.get("plan_key"),
            customer_id=obj.get("customer"),
            subscription_id=obj.get("subscription"),
            **base,
        )

    if kind_in in {
        "customer.subscription.created",
        "customer.subscription.updated",
        "customer.subscription.deleted",
    }:
        meta = obj.get("metadata") or {}
        state = str(obj.get("status", ""))
        if kind_in.endswith("deleted") or state in _CANCELED:
            kind = "subscription.canceled"
        elif state in _PAST_DUE:
            kind = "subscription.past_due"
        elif state in _ACTIVE:
            kind = "subscription.active"
        else:
            kind = "ignored"
        end = obj.get("current_period_end")
        return WebhookEvent(
            kind=kind,
            org_id=meta.get("org_id"),
            plan_key=meta.get("plan_key"),
            customer_id=obj.get("customer"),
            subscription_id=obj.get("id"),
            current_period_end=datetime.fromtimestamp(int(end), UTC) if end else None,
            **base,
        )

    if kind_in == "invoice.payment_failed":
        return WebhookEvent(
            kind="subscription.past_due",
            customer_id=obj.get("customer"),
            subscription_id=obj.get("subscription"),
            **base,
        )

    return WebhookEvent(kind="ignored", **base)
