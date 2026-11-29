"""Outbound webhooks (P5-19).

Signature: ``X-VisionPilot-Signature: t=<unix seconds>,v1=<hex>[,v1=<hex>]`` where each ``v1`` is
HMAC-SHA256 over ``"<t>.<raw body>"`` with an endpoint secret. During a rotation the header
carries a signature for the new secret and one for the previous secret, so a receiver can switch
at its own pace within the overlap. Receivers should reject timestamps older than a few minutes
and compare in constant time.

Delivery is a database row with ``next_attempt_at`` (the same pattern as action deliveries), so a
crash or deploy loses nothing and any replica can send. A sweep claims a due row by moving
``next_attempt_at`` forward with a conditional UPDATE before it sends, so two replicas cannot
send the same row.

Every request goes through ``safefetch`` (SSRF guard, pinned IP, no redirects, size cap).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from visionpilot_core.crypto import decrypt_secret, encrypt_secret
from visionpilot_core.devices.adapters import HttpRequest, HttpResponse, UnsafeTarget

from ..config import get_settings
from ..db import rowcount, session_scope
from ..models import WebhookDelivery, WebhookEndpoint
from .netguard import resolve_public_url
from .planlimits import WEBHOOK_ROWS_HARD_MAX, webhook_rows_per_sweep
from .safefetch import safe_request

log = logging.getLogger(__name__)

SIGNATURE_HEADER = "X-VisionPilot-Signature"
EVENT_HEADER = "X-VisionPilot-Event"
DELIVERY_HEADER = "X-VisionPilot-Delivery"
SECRET_PREFIX = "whsec_"
ROTATION_OVERLAP = timedelta(hours=24)
EVENT_TYPES = ("event.created", "webhook.test")
#: Seconds to wait after attempt 1, 2, 3, ...; the last value repeats.
BACKOFF_SECONDS = (30, 120, 600, 3600, 21600)
CLAIM_SECONDS = 120
BATCH = 100
#: Default rows one endpoint contributes to a sweep (``WEBHOOK_ROWS_PER_ENDPOINT``, overridable
#: per plan, bounded by ``WEBHOOK_ROWS_HARD_MAX``). A dead receiver cannot fill the batch.
MAX_ROWS_PER_ENDPOINT = 5
SEND_CONCURRENCY = 10
#: One at a time per endpoint: failure counters on the endpoint row are read-modify-write.
PER_ENDPOINT_CONCURRENCY = 1

Sender = Callable[..., Awaitable[HttpResponse]]


async def https_sender(request: HttpRequest, **kwargs: Any) -> HttpResponse:
    """Production sender: SSRF guard, https only, 64 KiB response cap."""
    return await safe_request(request, schemes=frozenset({"https"}), max_bytes=65_536, **kwargs)


def new_secret() -> str:
    return SECRET_PREFIX + secrets.token_urlsafe(32)


def seal(secret: str) -> str:
    return encrypt_secret(secret)


def sign(secret: str, timestamp: int, body: bytes) -> str:
    message = str(timestamp).encode() + b"." + body
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def signature_header(secrets_list: list[str], timestamp: int, body: bytes) -> str:
    parts = [f"t={timestamp}"] + [f"v1={sign(s, timestamp, body)}" for s in secrets_list]
    return ",".join(parts)


def verify_signature(
    secret: str, header: str, body: bytes, *, tolerance: int = 300, now: float | None = None
) -> bool:
    """Receiver-side check, also used by the tests and documented for customers."""
    fields = [p.split("=", 1) for p in header.split(",") if "=" in p]
    stamps = [v for k, v in fields if k == "t"]
    sigs = [v for k, v in fields if k == "v1"]
    if len(stamps) != 1 or not sigs:
        return False
    try:
        ts = int(stamps[0])
    except ValueError:
        return False
    if abs((now if now is not None else time.time()) - ts) > tolerance:
        return False
    expected = sign(secret, ts, body)
    return any(hmac.compare_digest(expected, s) for s in sigs)


def backoff_seconds(attempts: int) -> int:
    """Delay before the next try, given how many attempts have been made."""
    index = min(max(attempts, 1) - 1, len(BACKOFF_SECONDS) - 1)
    return BACKOFF_SECONDS[index]


async def validate_url(url: str, *, resolver=None) -> None:  # noqa: ANN001
    """Refuse a URL the SSRF guard would refuse at send time. Raises :class:`UnsafeUrl`."""
    await resolve_public_url(url, schemes=frozenset({"https"}), resolver=resolver)


def _body(delivery: WebhookDelivery) -> bytes:
    return json.dumps(
        {
            "id": delivery.id,
            "type": delivery.event_type,
            "createdAt": delivery.created_at.isoformat(),
            "data": delivery.payload,
        },
        separators=(",", ":"),
        sort_keys=True,
    ).encode()


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def signing_secrets(endpoint: WebhookEndpoint, now: datetime) -> list[str]:
    out = [decrypt_secret(endpoint.secret_encrypted)]
    expires = _aware(endpoint.previous_secret_expires_at)
    if endpoint.previous_secret_encrypted and expires is not None and expires > now:
        out.append(decrypt_secret(endpoint.previous_secret_encrypted))
    return out


async def enqueue(
    session: AsyncSession, org_id: str, event_type: str, payload: dict[str, Any]
) -> int:
    """Create a delivery row for every active endpoint subscribed to ``event_type``."""
    endpoints = (
        (
            await session.execute(
                sa.select(WebhookEndpoint).where(
                    WebhookEndpoint.org_id == org_id, WebhookEndpoint.active.is_(True)
                )
            )
        )
        .scalars()
        .all()
    )
    created = 0
    now = datetime.now(UTC)
    for endpoint in endpoints:
        wanted = endpoint.event_types or ["*"]
        if "*" not in wanted and event_type not in wanted:
            continue
        session.add(
            WebhookDelivery(
                org_id=org_id,
                endpoint_id=endpoint.id,
                event_type=event_type,
                payload=payload,
                status="pending",
                next_attempt_at=now,
            )
        )
        created += 1
    if created:
        await session.flush()
    return created


async def enqueue_one(
    session: AsyncSession, endpoint: WebhookEndpoint, event_type: str, payload: dict[str, Any]
) -> WebhookDelivery:
    delivery = WebhookDelivery(
        org_id=endpoint.org_id,
        endpoint_id=endpoint.id,
        event_type=event_type,
        payload=payload,
        status="pending",
        next_attempt_at=datetime.now(UTC),
    )
    session.add(delivery)
    await session.flush()
    return delivery


async def deliver_due(sender: Sender, *, now: datetime | None = None) -> int:
    """Send every due delivery once, concurrently. Returns how many were attempted.

    A sweep takes at most the per-plan cap (default 5) of rows per endpoint, so a dead receiver
    cannot fill the batch and hold up the others; its backlog drains over later sweeps. At most
    ``SEND_CONCURRENCY`` sends run at once and at most ``PER_ENDPOINT_CONCURRENCY`` to
    one endpoint, so a slow receiver delays only its own deliveries.
    """
    settings = get_settings()
    when = now or datetime.now(UTC)
    async with session_scope() as session:
        ranked = (
            sa.select(
                WebhookDelivery.id.label("id"),
                WebhookDelivery.endpoint_id.label("endpoint_id"),
                WebhookDelivery.next_attempt_at.label("next_attempt_at"),
                sa.func.row_number()
                .over(
                    partition_by=WebhookDelivery.endpoint_id,
                    order_by=WebhookDelivery.next_attempt_at.asc(),
                )
                .label("rn"),
            )
            .where(
                WebhookDelivery.status == "pending",
                WebhookDelivery.next_attempt_at <= when,
            )
            .subquery()
        )
        candidates = (
            await session.execute(
                sa.select(ranked.c.id, ranked.c.endpoint_id, ranked.c.rn, WebhookEndpoint.org_id)
                .join(WebhookEndpoint, WebhookEndpoint.id == ranked.c.endpoint_id)
                .where(ranked.c.rn <= WEBHOOK_ROWS_HARD_MAX)
                .order_by(ranked.c.next_attempt_at.asc())
                .limit(BATCH * 4)
            )
        ).all()
        caps: dict[str, int] = {}
        due: list[tuple[str, str]] = []
        for delivery_id, endpoint_id, rank, org_id in candidates:
            if org_id not in caps:
                caps[org_id] = await webhook_rows_per_sweep(session, org_id)
            if rank <= caps[org_id]:
                due.append((delivery_id, endpoint_id))
            if len(due) >= BATCH:
                break
    overall = asyncio.Semaphore(SEND_CONCURRENCY)
    per_endpoint: dict[str, asyncio.Semaphore] = {}
    failed_endpoints: set[str] = set()

    async def one(delivery_id: str, endpoint_id: str) -> bool:
        gate = per_endpoint.setdefault(endpoint_id, asyncio.Semaphore(PER_ENDPOINT_CONCURRENCY))
        async with gate, overall:
            if endpoint_id in failed_endpoints:
                # One failure is enough for this sweep; the rest stay pending for the next one.
                return False
            async with session_scope() as session:
                claimed = await session.execute(
                    sa.update(WebhookDelivery)
                    .where(
                        WebhookDelivery.id == delivery_id,
                        WebhookDelivery.status == "pending",
                        WebhookDelivery.next_attempt_at <= when,
                    )
                    .values(next_attempt_at=when + timedelta(seconds=CLAIM_SECONDS))
                )
                if rowcount(claimed) != 1:
                    return False
            async with session_scope() as session:
                ok = await _attempt(session, delivery_id, sender, settings, when)
            if not ok:
                failed_endpoints.add(endpoint_id)
            return True

    results = await asyncio.gather(*(one(d, e) for d, e in due))
    return sum(1 for r in results if r)


async def _attempt(
    session: AsyncSession, delivery_id: str, sender: Sender, settings, now: datetime
) -> bool:  # noqa: ANN001
    """Attempt one delivery. False when the send failed, so the sweep can skip the endpoint."""
    delivery = await session.get(WebhookDelivery, delivery_id)
    if delivery is None or delivery.status != "pending":
        return True
    endpoint = await session.get(WebhookEndpoint, delivery.endpoint_id)
    delivery.attempts += 1
    if endpoint is None or not endpoint.active:
        delivery.status = "failed"
        delivery.last_error = "endpoint disabled or removed"
        delivery.next_attempt_at = None
        return True

    body = _body(delivery)
    timestamp = int(now.timestamp())
    error: str | None = None
    status_code: int | None = None
    try:
        header = signature_header(signing_secrets(endpoint, now), timestamp, body)
        response = await sender(
            HttpRequest(
                method="POST",
                url=endpoint.url,
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": "VisionPilot-Webhooks/1",
                    SIGNATURE_HEADER: header,
                    EVENT_HEADER: delivery.event_type,
                    DELIVERY_HEADER: delivery.id,
                },
                body=body,
            ),
            timeout_s=settings.WEBHOOK_TIMEOUT_SECONDS,
        )
        status_code = response.status
        if not 200 <= response.status < 300:
            error = f"HTTP {response.status}"
    except UnsafeTarget as exc:
        error = f"blocked target: {exc}"[:300]
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"[:300]

    delivery.last_status_code = status_code
    if error is None:
        delivery.status = "delivered"
        delivery.delivered_at = now
        delivery.last_error = None
        delivery.next_attempt_at = None
        endpoint.consecutive_failures = 0
        return True

    delivery.last_error = error
    endpoint.consecutive_failures += 1
    # A blocked target will not get better by waiting; fail it now.
    final = error.startswith("blocked target") or delivery.attempts >= settings.WEBHOOK_MAX_ATTEMPTS
    if final:
        delivery.status = "failed"
        delivery.next_attempt_at = None
    else:
        delivery.next_attempt_at = now + timedelta(seconds=backoff_seconds(delivery.attempts))
    if endpoint.consecutive_failures >= settings.WEBHOOK_DISABLE_AFTER_FAILURES:
        endpoint.active = False
        endpoint.disabled_reason = "Too many consecutive failures"
        log.warning("webhook endpoint %s disabled after repeated failures", endpoint.id)
    return False


async def prune_log(*, now: datetime | None = None) -> int:
    """Delete finished deliveries past the log retention, in bounded batches."""
    cutoff = (now or datetime.now(UTC)) - timedelta(days=get_settings().WEBHOOK_LOG_RETENTION_DAYS)
    removed = 0
    for _ in range(100):
        async with session_scope() as session:
            ids = list(
                (
                    await session.execute(
                        sa.select(WebhookDelivery.id)
                        .where(
                            WebhookDelivery.created_at < cutoff,
                            WebhookDelivery.status != "pending",
                        )
                        .limit(1000)
                    )
                )
                .scalars()
                .all()
            )
            if not ids:
                break
            await session.execute(sa.delete(WebhookDelivery).where(WebhookDelivery.id.in_(ids)))
            removed += len(ids)
    return removed
