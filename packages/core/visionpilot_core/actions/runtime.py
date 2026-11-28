"""What the webhook, push and voice handlers need from the API process.

Same split as the relay handler: this package knows the contract, the API supplies the
implementation (database, flag service, SSRF-guarded HTTP) at startup through
:func:`set_action_runtime`. Tests drop in a fake. With no runtime registered the handlers fail
permanently with a clear message instead of guessing.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from ..devices.adapters import HttpRequest, HttpResponse

FLAG_WEBHOOKS = "feature.webhooks"
FLAG_PUSH = "feature.push"
FLAG_VOICE = "feature.voice"


@dataclass(slots=True)
class PushOutcome:
    sent: int = 0
    #: Subscriptions the push service reported gone (404 or 410) and that were deleted.
    removed: int = 0
    #: Transient failures (429, 5xx, network). Worth another attempt.
    transient: int = 0
    #: Permanent rejections that left the subscription in place.
    rejected: int = 0
    subscriptions: int = 0


class ActionRuntime(Protocol):
    async def feature_enabled(self, org_id: str, flag_key: str) -> bool: ...

    async def http_send(self, request: HttpRequest) -> HttpResponse:
        """SSRF-guarded send. Raises ``UnsafeTarget`` when the guard refuses the URL."""
        ...

    async def push_send(self, org_id: str, target: str, message: dict[str, str]) -> PushOutcome:
        """Push to the subscriptions of ``target`` (a user id, or ``*`` for the whole org)."""
        ...

    async def voice_refusal(self, org_id: str, phone: str, now: datetime) -> str | None:
        """Why a call may not be placed (no consent, hourly bucket, monthly cap), or None."""
        ...


_runtime: ActionRuntime | None = None


def set_action_runtime(runtime: ActionRuntime | None) -> None:
    global _runtime
    _runtime = runtime


def get_action_runtime() -> ActionRuntime | None:
    return _runtime
