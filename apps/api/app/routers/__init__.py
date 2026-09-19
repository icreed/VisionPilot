"""HTTP routers.

Authentication posture: FastAPI has no equivalent of a global guard with a per-route opt-out, so
each router that touches tenant data declares its dependency at construction
(``dependencies=[Depends(require_member)]``). Enforcement is therefore visible in one place per
router rather than implied by a decorator on individual handlers, and the genuinely public
routes — health, login, refresh, acknowledge — simply omit it.
"""

from . import admin, auth, catalog, deliveries, events, health, sources, triggers

__all__ = [
    "admin",
    "auth",
    "catalog",
    "deliveries",
    "events",
    "health",
    "sources",
    "triggers",
]
