"""Applying webhook events to plan state, and choosing a provider from settings."""

from __future__ import annotations

import hashlib
import logging
from datetime import UTC

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ...config import Settings
from ...models import BillingEvent, Organization, OrgPlanState, Plan
from .. import audit
from ..quotas import ensure_default_plans
from .base import BillingProvider, BillingUnavailable, WebhookEvent
from .fake import FakeBillingProvider
from .stripe import StripeAdapter

log = logging.getLogger(__name__)


def build_provider(settings: Settings) -> BillingProvider:
    name = settings.BILLING_PROVIDER.lower()
    if name == "fake":
        return FakeBillingProvider(
            settings.BILLING_WEBHOOK_SECRET, settings.BILLING_WEBHOOK_TOLERANCE_SECONDS
        )
    if name == "stripe":
        return StripeAdapter(
            settings.BILLING_API_KEY,
            settings.BILLING_WEBHOOK_SECRET,
            settings.BILLING_WEBHOOK_TOLERANCE_SECONDS,
        )
    raise BillingUnavailable(f"unknown billing provider {settings.BILLING_PROVIDER!r}")


async def apply_webhook(
    session: AsyncSession, provider: str, event: WebhookEvent, payload: bytes
) -> str:
    """Record ``event`` once and update plan state. Returns ``applied``, ``ignored`` or
    ``duplicate``.

    Idempotency comes from the unique ``(provider, event_id)`` row, inserted first inside a
    savepoint: a redelivery violates the constraint and changes nothing. Events older than the
    newest one already applied are recorded but do not move the state backwards.
    """
    await ensure_default_plans(session)
    org_id = event.org_id
    state: OrgPlanState | None = None
    if org_id is None and event.customer_id:
        state = (
            await session.execute(
                sa.select(OrgPlanState).where(OrgPlanState.customer_id == event.customer_id)
            )
        ).scalar_one_or_none()
        org_id = state.org_id if state else None

    org_exists = False
    if event.kind != "ignored" and org_id:
        org_exists = (
            await session.execute(sa.select(Organization.id).where(Organization.id == org_id))
        ).scalar_one_or_none() is not None

    plan_key = event.plan_key
    if org_exists and plan_key is None and event.kind != "subscription.canceled":
        # Events without plan metadata keep the plan the org is already on.
        plan_key = (
            await session.execute(
                sa.select(OrgPlanState.plan_key).where(OrgPlanState.org_id == org_id)
            )
        ).scalar_one_or_none()

    plan_ok = False
    if plan_key is not None:
        plan_ok = (
            await session.execute(
                sa.select(Plan.id).where(Plan.key == plan_key, Plan.active.is_(True))
            )
        ).scalar_one_or_none() is not None

    applicable = org_exists and (event.kind == "subscription.canceled" or plan_ok)
    outcome = "applied" if applicable else "ignored"

    try:
        async with session.begin_nested():
            session.add(
                BillingEvent(
                    provider=provider,
                    event_id=event.id,
                    type=event.type[:60],
                    org_id=org_id,
                    outcome=outcome,
                    payload_sha256=hashlib.sha256(payload).hexdigest(),
                )
            )
    except IntegrityError:
        # An event first ignored because its org or plan was not known yet may apply on a
        # redelivery. The conditional UPDATE lets exactly one retry take it over.
        if outcome != "applied":
            return "duplicate"
        reclaimed = await session.execute(
            sa.update(BillingEvent)
            .where(
                BillingEvent.provider == provider,
                BillingEvent.event_id == event.id,
                BillingEvent.outcome == "ignored",
            )
            .values(outcome="applied", org_id=org_id)
        )
        if reclaimed.rowcount != 1:  # type: ignore[attr-defined]
            return "duplicate"

    if outcome != "applied" or org_id is None:
        await session.commit()
        return "ignored"

    row = (
        await session.execute(sa.select(OrgPlanState).where(OrgPlanState.org_id == org_id))
    ).scalar_one_or_none()
    if row is None:
        row = OrgPlanState(org_id=org_id, plan_key="free", status="active")
        session.add(row)

    last = row.last_event_at
    if last is not None and last.tzinfo is None:
        last = last.replace(tzinfo=UTC)
    if last is not None and event.created < last:
        # Older than what is already applied.
        await session.execute(
            sa.update(BillingEvent)
            .where(BillingEvent.provider == provider, BillingEvent.event_id == event.id)
            .values(outcome="ignored_stale")
        )
        await session.commit()
        return "ignored"

    if event.kind == "subscription.canceled":
        row.plan_key = "free"
        row.status = "canceled"
    elif event.kind == "subscription.past_due":
        row.status = "past_due"
        if plan_key:
            row.plan_key = plan_key
    else:
        row.status = "active"
        if plan_key:
            row.plan_key = plan_key
    row.provider = provider
    if event.customer_id:
        row.customer_id = event.customer_id
    if event.subscription_id:
        row.subscription_id = event.subscription_id
    if event.current_period_end:
        row.current_period_end = event.current_period_end
    row.last_event_at = event.created

    # Plan-scoped feature flag rules read this column, so it follows the billing state.
    await session.execute(
        sa.update(Organization).where(Organization.id == org_id).values(plan=row.plan_key)
    )
    await audit.record(
        session,
        action="billing.plan_changed",
        target_type="organization",
        target_id=org_id,
        org_id=org_id,
        metadata={
            "provider": provider,
            "event": event.id,
            "kind": event.kind,
            "plan": row.plan_key,
        },
    )
    await session.commit()
    return "applied"
