"""Prometheus scrape endpoint.

Off until ``feature.metrics`` is on (404 while off). When on it still needs one of: a bearer token
equal to ``METRICS_TOKEN``, or a client address inside ``METRICS_ALLOWED_NETWORKS``. With
neither configured it answers 403, so turning the flag on alone never exposes operational data.
"""

from __future__ import annotations

import hmac
import ipaddress
import logging

from fastapi import APIRouter, HTTPException, Request, Response, status
from visionpilot_core.constants import Streams
from visionpilot_core.telemetry import CONTENT_TYPE, MQTT_CONNECTED, QUEUE_DEPTH, render_metrics

from ..clientip import parse_networks, resolve_client_ip
from ..config import get_settings
from ..db import session_scope
from ..services.flags import EvalContext

log = logging.getLogger(__name__)

router = APIRouter(tags=["metrics"], include_in_schema=False)

_STREAMS = {
    "events": Streams.EVENTS,
    "candidates": Streams.CANDIDATES,
    "clips_ready": Streams.CLIPS_READY,
}


def _authorised(request: Request) -> bool:
    settings = get_settings()
    token = settings.METRICS_TOKEN
    if token:
        header = request.headers.get("authorization", "")
        scheme, _, supplied = header.partition(" ")
        if scheme.lower() == "bearer" and hmac.compare_digest(supplied.strip(), token):
            return True
    networks = parse_networks(settings.METRICS_ALLOWED_NETWORKS)
    if networks:
        peer = request.client.host if request.client else None
        client = resolve_client_ip(
            peer,
            request.headers.get("x-forwarded-for"),
            parse_networks(settings.TRUSTED_PROXIES),
        )
        if client is not None:
            try:
                address = ipaddress.ip_address(client)
            except ValueError:
                return False
            return any(address in net for net in networks)
    return False


@router.get("/metrics")
async def metrics(request: Request) -> Response:
    async with session_scope() as session:
        enabled = await request.app.state.flags.is_enabled(
            session, "feature.metrics", EvalContext()
        )
    if not enabled:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    if not _authorised(request):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Forbidden")

    bus = getattr(request.app.state, "bus", None)
    if bus is not None:
        for label, stream in _STREAMS.items():
            try:
                QUEUE_DEPTH.set(await bus.length(stream), stream=label)
            except Exception:  # noqa: BLE001 - a scrape must not fail because Redis is down
                log.debug("queue depth unavailable for %s", stream)
    transport = getattr(getattr(request.app.state, "devices", None), "transport", None)
    MQTT_CONNECTED.set(1.0 if getattr(transport, "connected", False) else 0.0)

    return Response(
        render_metrics(), media_type=CONTENT_TYPE, headers={"Cache-Control": "no-store"}
    )
