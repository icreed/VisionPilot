"""Billing: a provider interface, a fake for tests and development, and a Stripe-shaped adapter.

No card data passes through or is stored here. Checkout and the customer portal are hosted by the
processor; this package only creates those sessions, verifies the signed webhooks the processor
sends back, and applies the resulting plan state idempotently.
"""

from .base import (
    BillingError,
    BillingProvider,
    BillingUnavailable,
    HostedSession,
    SignatureError,
    WebhookEvent,
)
from .fake import FakeBillingProvider
from .service import apply_webhook, build_provider
from .stripe import StripeAdapter

__all__ = [
    "BillingError",
    "BillingProvider",
    "BillingUnavailable",
    "FakeBillingProvider",
    "HostedSession",
    "SignatureError",
    "StripeAdapter",
    "WebhookEvent",
    "apply_webhook",
    "build_provider",
]
