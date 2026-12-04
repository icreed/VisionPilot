"""Live event feed over Socket.IO.

``python-socketio`` rather than FastAPI's native WebSockets, specifically so the wire protocol
stays compatible with the ``socket.io-client`` the existing frontend already uses — rooms,
reconnection, and event names all work unchanged, so the port needed no frontend work.

Sockets join a room named after their organisation and broadcasts are addressed to that room, so
tenant isolation is structural rather than a per-message filter: there is no code path that can
emit one tenant's event into another tenant's socket.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

import jwt
import socketio

from .config import Settings
from .security import decode_access_token
from .services.ratelimit import RateLimiter

log = logging.getLogger(__name__)


def build_client_manager(
    settings: Settings, *, factory: Callable[[str], Any] | None = None
) -> Any | None:
    """Redis client manager so rooms and emits fan out across API replicas.

    Returns None (single process, in-memory rooms) unless ``REALTIME_REDIS_ADAPTER`` is on.
    ``factory`` replaces ``socketio.AsyncRedisManager`` in tests. Not exercised against a real
    Redis from this repository, see docs/VERIFICATION.md.
    """
    if not settings.REALTIME_REDIS_ADAPTER:
        return None
    make = factory or socketio.AsyncRedisManager
    return make(settings.REDIS_URL)


class Realtime:
    def __init__(
        self,
        cors_origins: list[str],
        limiter: RateLimiter | None = None,
        client_manager: Any | None = None,
    ) -> None:
        #: Used to make a connect ticket single use across replicas.
        self.limiter = limiter
        self.server = socketio.AsyncServer(
            async_mode="asgi",
            cors_allowed_origins=cors_origins,
            client_manager=client_manager,
            logger=False,
            engineio_logger=False,
        )
        self._register()

    def _register(self) -> None:
        @self.server.event(namespace="/live")
        async def connect(sid: str, _environ: dict, auth: dict | None = None) -> bool:
            """Authenticate on connect.

            The HTTP dependencies do not cover a Socket.IO handshake, so without this the feed
            would be readable by anyone who knew the URL.
            """
            auth = auth or {}
            ticket = auth.get("ticket")
            token = auth.get("token")
            if ticket:
                # Browser path: a 30 second single-use ticket from POST /auth/ws-ticket.
                from .routers.account import decode_ws_ticket

                try:
                    data = decode_ws_ticket(ticket)
                except (jwt.PyJWTError, KeyError, ValueError):
                    return False
                if self.limiter is not None:
                    decision = await self.limiter.check(
                        f"ws-ticket:{data['jti']}", 1, 120.0, fail_closed=True
                    )
                    if not decision.allowed:
                        return False
                org_id, user_id = data["org"], data["sub"]
            elif token:
                try:
                    claims = decode_access_token(token)
                except (jwt.PyJWTError, KeyError, ValueError):
                    return False
                org_id, user_id = claims.org_id, claims.user_id
            else:
                # Never explain why: an unauthenticated socket gets no oracle.
                return False

            await self.server.save_session(
                sid,
                {"org_id": org_id, "user_id": user_id},
                namespace="/live",
            )
            await self.server.enter_room(sid, _room(org_id), namespace="/live")
            return True

        @self.server.event(namespace="/live")
        async def disconnect(sid: str) -> None:
            log.debug("socket %s disconnected", sid)

    # ------------------------------------------------------------------ emitters

    async def emit_event(self, org_id: str, payload: dict[str, Any]) -> None:
        await self.server.emit("event.created", payload, room=_room(org_id), namespace="/live")

    async def emit_rule_fired(self, org_id: str, payload: dict[str, Any]) -> None:
        await self.server.emit("rule.fired", payload, room=_room(org_id), namespace="/live")

    async def emit_clip_ready(self, org_id: str, event_id: str) -> None:
        await self.server.emit(
            "event.clip_ready", {"eventId": event_id}, room=_room(org_id), namespace="/live"
        )

    async def emit_source_status(
        self, org_id: str, source_id: str, status: str, error: str | None = None
    ) -> None:
        await self.server.emit(
            "source.status",
            {"sourceId": source_id, "status": status, "error": error},
            room=_room(org_id),
            namespace="/live",
        )

    def asgi_app(self, other_asgi_app):  # noqa: ANN001, ANN201
        """Wrap the FastAPI app so Socket.IO handles its own paths and passes the rest through."""
        return socketio.ASGIApp(self.server, other_asgi_app=other_asgi_app)


def _room(org_id: str) -> str:
    return f"org:{org_id}"
