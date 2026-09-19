"""Liveness and readiness."""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import sqlalchemy as sa
from fastapi import APIRouter, Request
from visionpilot_core.constants import RedisKeys, Streams

from ..db import get_session_factory
from ..schemas import HealthResponse, ReadyCheck, ReadyResponse

log = logging.getLogger(__name__)

# Public: a health check that required a token could not be used by a load balancer.
router = APIRouter(prefix="/health", tags=["health"])


@router.get("", response_model=HealthResponse)
async def health() -> HealthResponse:
    """Liveness. Intentionally dependency-free so it cannot fail a rolling deploy."""
    return HealthResponse(status="ok", timestamp=datetime.now(UTC))


@router.get("/ready", response_model=ReadyResponse)
async def ready(request: Request) -> ReadyResponse:
    """Readiness plus pipeline depth.

    ``pendingEvents`` is the number to alert on: a growing backlog on ``vp:events`` means
    inference is outrunning the API, and the first symptom users would otherwise notice is
    late alerts with no obvious cause.
    """
    checks: dict[str, ReadyCheck] = {}

    try:
        async with get_session_factory()() as session:
            await session.execute(sa.text("SELECT 1"))
        checks["database"] = ReadyCheck(ok=True)
    except Exception as exc:  # noqa: BLE001
        checks["database"] = ReadyCheck(ok=False, detail=str(exc)[:200])

    bus = getattr(request.app.state, "bus", None)
    if bus is None:
        checks["redis"] = ReadyCheck(ok=False, detail="not initialised")
    else:
        try:
            await bus.ping()
            checks["redis"] = ReadyCheck(ok=True)
        except Exception as exc:  # noqa: BLE001
            checks["redis"] = ReadyCheck(ok=False, detail=str(exc)[:200])

    pipeline: dict[str, int | None] = {}
    if bus is not None and checks["redis"].ok:

        async def _safe_len(stream: str) -> int | None:
            try:
                return await bus.length(stream)
            except Exception:  # noqa: BLE001
                return None

        pipeline = {
            "pendingEvents": await _safe_len(Streams.EVENTS),
            "pendingCandidates": await _safe_len(Streams.CANDIDATES),
            "pendingClips": await _safe_len(Streams.CLIPS_READY),
        }
        try:
            pipeline["activeSources"] = int(await bus.client.scard(RedisKeys.ACTIVE_SOURCES))
        except Exception:  # noqa: BLE001
            pipeline["activeSources"] = None

    overall = "ok" if all(c.ok for c in checks.values()) else "degraded"
    return ReadyResponse(status=overall, checks=checks, pipeline=pipeline)
