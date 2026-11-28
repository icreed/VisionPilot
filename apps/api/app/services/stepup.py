"""Step-up challenge hook for login (CAPTCHA).

When failures against one account pile up across many IPs, login asks for a challenge token
instead of locking the account, so a third party cannot lock the owner out. The verifier is a
hook: ``app.state.step_up_verifier`` holds an object with ``async verify(token, ip) -> bool``.
``build_verifier`` wires the provider named in settings. Cloudflare Turnstile is the only
built-in. It has not been run against the live service from this repository.
"""

from __future__ import annotations

import logging
from typing import Protocol

import httpx

from ..config import Settings

log = logging.getLogger(__name__)

TURNSTILE_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"


class StepUpVerifier(Protocol):
    async def verify(self, token: str, ip: str | None) -> bool: ...


class TurnstileVerifier:
    def __init__(self, secret: str, *, url: str = TURNSTILE_URL) -> None:
        self._secret = secret
        self._url = url

    async def verify(self, token: str, ip: str | None) -> bool:
        data = {"secret": self._secret, "response": token}
        if ip:
            data["remoteip"] = ip
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                reply = await client.post(self._url, data=data)
            return reply.status_code == 200 and reply.json().get("success") is True
        except (httpx.HTTPError, ValueError) as exc:
            # Fail closed: an unreachable provider must not turn the challenge off.
            log.error("step-up verification failed: %s", type(exc).__name__)
            return False


def build_verifier(settings: Settings) -> StepUpVerifier | None:
    if settings.LOGIN_STEPUP_PROVIDER == "turnstile" and settings.LOGIN_STEPUP_SECRET:
        return TurnstileVerifier(settings.LOGIN_STEPUP_SECRET)
    return None
