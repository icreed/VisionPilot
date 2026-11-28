"""Plans, hosted checkout and portal, and the processor webhook. Behind ``feature.billing``.

No card data touches this service. Checkout and the portal are processor-hosted pages; the
browser is redirected to the URL returned here. Plan state changes only through the signed
webhook, never from the browser returning from checkout.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Annotated, Any

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import Field
from visionpilot_core.schema import CamelModel

from ..config import get_settings
from ..deps import (
    AdminDep,
    ClientIpDep,
    CurrentUserDep,
    SessionDep,
    require_flag,
    require_member,
    require_public_flag,
)
from ..models import OrgPlanState, Plan
from ..pagination import Page, paginate
from ..services import audit
from ..services.billing import (
    BillingProvider,
    BillingUnavailable,
    SignatureError,
    apply_webhook,
    build_provider,
)
from ..services.quotas import effective_plan_key, ensure_default_plans

log = logging.getLogger(__name__)

FLAG = "feature.billing"

router = APIRouter(
    prefix="/billing",
    tags=["billing"],
    dependencies=[Depends(require_member), Depends(require_flag(FLAG))],
)
webhook_router = APIRouter(
    prefix="/billing/webhooks",
    tags=["billing"],
    dependencies=[Depends(require_public_flag(FLAG))],
)

CHECKOUT_LIMIT = (10, 60.0)


def get_provider(request: Request) -> BillingProvider:
    provider = getattr(request.app.state, "billing_provider", None)
    if provider is None:
        try:
            provider = build_provider(get_settings())
        except BillingUnavailable as exc:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from None
        request.app.state.billing_provider = provider
    return provider


class PlanOut(CamelModel):
    key: str
    name: str
    price_cents: int
    soft_threshold_pct: int
    limits: dict[str, Any]
    purchasable: bool


class PlanStateOut(CamelModel):
    plan_key: str
    status: str
    provider: str | None
    current_period_end: datetime | None
    has_customer: bool


class CheckoutIn(CamelModel):
    plan_key: Annotated[str, Field(min_length=1, max_length=32)]


class UrlOut(CamelModel):
    url: str


def _plan_out(plan: Plan) -> PlanOut:
    return PlanOut(
        key=plan.key,
        name=plan.name,
        price_cents=plan.price_cents,
        soft_threshold_pct=plan.soft_threshold_pct,
        limits=dict(plan.limits or {}),
        purchasable=bool(plan.processor_price_id),
    )


@router.get("/plans", response_model=Page[PlanOut])
async def list_plans(
    session: SessionDep,
    limit: Annotated[int | None, Query(ge=1, le=200)] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[PlanOut]:
    await ensure_default_plans(session)
    await session.commit()
    rows, next_cursor = await paginate(
        session,
        sa.select(Plan).where(Plan.active.is_(True)),
        sort_col=Plan.price_cents,
        id_col=Plan.id,
        limit=limit,
        cursor=cursor,
        key_of=lambda r: (r[0].price_cents, r[0].id),
        descending=False,
    )
    return Page[PlanOut](items=[_plan_out(p) for (p,) in rows], next_cursor=next_cursor)


@router.get("/state", response_model=PlanStateOut)
async def plan_state(session: SessionDep, user: CurrentUserDep) -> PlanStateOut:
    state = (
        await session.execute(sa.select(OrgPlanState).where(OrgPlanState.org_id == user.org_id))
    ).scalar_one_or_none()
    return PlanStateOut(
        plan_key=await effective_plan_key(session, user.org_id),
        status=state.status if state else "active",
        provider=state.provider if state else None,
        current_period_end=state.current_period_end if state else None,
        has_customer=bool(state and state.customer_id),
    )


async def _limit(request: Request, key: str) -> None:
    decision = await request.app.state.rate_limiter.check(
        key, CHECKOUT_LIMIT[0], CHECKOUT_LIMIT[1], fail_closed=False
    )
    if not decision.allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many requests",
            headers={"Retry-After": str(decision.retry_after)},
        )


@router.post("/checkout", response_model=UrlOut)
async def checkout(
    body: CheckoutIn,
    request: Request,
    session: SessionDep,
    user: AdminDep,
    ip: ClientIpDep,
) -> UrlOut:
    """Start hosted checkout for ``planKey``. Returns the processor URL to redirect to."""
    await _limit(request, f"billing-checkout:{user.id}")
    await ensure_default_plans(session)
    plan = (
        await session.execute(
            sa.select(Plan).where(Plan.key == body.plan_key, Plan.active.is_(True))
        )
    ).scalar_one_or_none()
    if plan is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown plan")
    if not plan.processor_price_id:
        raise HTTPException(status.HTTP_409_CONFLICT, "This plan is not available for purchase")
    state = (
        await session.execute(sa.select(OrgPlanState).where(OrgPlanState.org_id == user.org_id))
    ).scalar_one_or_none()
    return_url = get_settings().BILLING_RETURN_URL
    provider = get_provider(request)
    try:
        hosted = await provider.create_checkout_session(
            org_id=user.org_id,
            plan_key=plan.key,
            price_id=plan.processor_price_id,
            customer_id=state.customer_id if state else None,
            success_url=f"{return_url}?checkout=success",
            cancel_url=f"{return_url}?checkout=cancelled",
        )
    except BillingUnavailable as exc:
        log.warning("checkout unavailable: %s", exc)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "Billing is temporarily unavailable"
        ) from None
    await audit.record(
        session,
        action="billing.checkout_started",
        target_type="organization",
        target_id=user.org_id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
        metadata={"plan": plan.key, "provider": provider.name},
    )
    await session.commit()
    return UrlOut(url=hosted.url)


@router.post("/portal", response_model=UrlOut)
async def portal(request: Request, session: SessionDep, user: AdminDep, ip: ClientIpDep) -> UrlOut:
    """Open the processor's customer portal (payment method, invoices, cancel)."""
    await _limit(request, f"billing-portal:{user.id}")
    state = (
        await session.execute(sa.select(OrgPlanState).where(OrgPlanState.org_id == user.org_id))
    ).scalar_one_or_none()
    if state is None or not state.customer_id:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "No billing account yet. Choose a plan first."
        )
    provider = get_provider(request)
    try:
        hosted = await provider.create_portal_session(
            customer_id=state.customer_id, return_url=get_settings().BILLING_RETURN_URL
        )
    except BillingUnavailable as exc:
        log.warning("portal unavailable: %s", exc)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "Billing is temporarily unavailable"
        ) from None
    await audit.record(
        session,
        action="billing.portal_opened",
        target_type="organization",
        target_id=user.org_id,
        org_id=user.org_id,
        actor_id=user.id,
        ip=ip,
    )
    await session.commit()
    return UrlOut(url=hosted.url)


class WebhookOut(CamelModel):
    status: str


@webhook_router.post("/{provider_name}", response_model=WebhookOut)
async def webhook(provider_name: str, request: Request, session: SessionDep) -> WebhookOut:
    """Processor webhook. Signature is verified over the raw body before anything is parsed.

    A repeated event id answers 200 with ``duplicate`` so the processor stops retrying.
    """
    provider = get_provider(request)
    if provider.name != provider_name:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    payload = await request.body()
    try:
        event = provider.verify_webhook(payload, {k.lower(): v for k, v in request.headers.items()})
    except SignatureError as exc:
        log.warning("rejected %s webhook: %s", provider_name, exc)
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid webhook") from None
    result = await apply_webhook(session, provider.name, event, payload)
    return WebhookOut(status=result)
