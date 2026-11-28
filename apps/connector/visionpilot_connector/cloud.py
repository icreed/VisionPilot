"""Cloud client: claim once, then send signed heartbeats. Outbound HTTPS only."""

from __future__ import annotations

import time
from datetime import datetime
from typing import Protocol

import httpx
from visionpilot_core import connector as proto
from visionpilot_core.devices.protocol import Rejection

from . import __version__
from .config import Credential


class CloudError(Exception):
    pass


class CloudApi(Protocol):
    async def heartbeat(
        self, *, queue_depth: int, capabilities: list[proto.Capability]
    ) -> proto.HeartbeatReply: ...


async def claim(api_url: str, token: str, *, client: httpx.AsyncClient | None = None) -> Credential:
    """Exchange the one-time registration token for the credential."""
    owned = client is None
    http = client or httpx.AsyncClient(timeout=15)
    try:
        response = await http.post(
            f"{api_url.rstrip('/')}/api/connectors/claim", json={"token": token}
        )
    except httpx.HTTPError as exc:
        raise CloudError(f"claim request failed: {exc.__class__.__name__}") from exc
    finally:
        if owned:
            await http.aclose()
    if response.status_code != 200:
        raise CloudError(f"claim refused with HTTP {response.status_code}")
    data = response.json()
    return Credential(
        connector_id=data["connectorId"],
        signing_key=data["signingKey"],
        heartbeat_interval_s=int(data.get("heartbeatIntervalS", 30)),
    )


class CloudClient:
    def __init__(
        self,
        api_url: str,
        credential: Credential,
        *,
        client: httpx.AsyncClient | None = None,
        started_at: float | None = None,
    ) -> None:
        self._url = f"{api_url.rstrip('/')}/api/connectors/heartbeat"
        self._credential = credential
        self._key = bytes.fromhex(credential.signing_key)
        self._http = client or httpx.AsyncClient(timeout=15)
        self._started = started_at if started_at is not None else time.monotonic()

    async def heartbeat(
        self,
        *,
        queue_depth: int,
        capabilities: list[proto.Capability],
        now: datetime | None = None,
    ) -> proto.HeartbeatReply:
        beat = proto.build_heartbeat(
            self._key,
            connector_id=self._credential.connector_id,
            version=__version__,
            uptime_s=int(time.monotonic() - self._started),
            queue_depth=queue_depth,
            capabilities=capabilities,
            now=now,
        )
        try:
            response = await self._http.post(self._url, json=beat.model_dump(mode="json"))
        except httpx.HTTPError as exc:
            raise CloudError(f"heartbeat failed: {exc.__class__.__name__}") from exc
        if response.status_code != 200:
            raise CloudError(f"heartbeat refused with HTTP {response.status_code}")
        reply = proto.HeartbeatReply.model_validate(response.json())
        # The reply carries camera URLs, so an unsigned or foreign reply is never used.
        rejection: Rejection | None = proto.verify_reply(
            self._key,
            reply,
            expected_connector_id=self._credential.connector_id,
            request_ts=beat.ts,
        )
        if rejection is not None:
            raise CloudError(f"heartbeat reply rejected: {rejection.value}")
        return reply

    async def aclose(self) -> None:
        await self._http.aclose()
