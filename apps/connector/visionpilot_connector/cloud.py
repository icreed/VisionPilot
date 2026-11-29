"""Cloud client: claim once, then send signed heartbeats. Outbound HTTPS only."""

from __future__ import annotations

import hashlib
import time
from datetime import datetime
from typing import Protocol

import httpx
from visionpilot_core import connector as proto
from visionpilot_core.devices import topics
from visionpilot_core.devices.command_keys import Ed25519Key, HmacKey, VerifierKeys
from visionpilot_core.devices.protocol import Rejection

from . import __version__
from .clips import ClipMuxer, ClipMuxError
from .config import Credential
from .state_queue import StateItem


class CloudError(Exception):
    """Cloud unreachable or refused. Retriable: queued data stays queued."""


class CloudRejected(CloudError):
    """The cloud understood and refused (4xx other than rate limit). Retrying will not help."""


class CloudApi(Protocol):
    async def heartbeat(
        self, *, queue_depth: int, capabilities: list[proto.Capability]
    ) -> proto.HeartbeatReply: ...

    async def poll_commands(self) -> list[proto.RelayedCommand]: ...

    async def upload_state(self, items: list[StateItem]) -> None: ...

    async def upload_frame(
        self, source_id: str, jpeg: bytes, captured_at: float, motion: float = 0.0
    ) -> None: ...

    async def fetch_device_keys(self) -> dict[str, list[bytes] | VerifierKeys]: ...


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
        org_id=str(data.get("orgId", "")),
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
        muxer: ClipMuxer | None = None,
    ) -> None:
        self._muxer = muxer
        self._url = f"{api_url.rstrip('/')}/api/connectors/heartbeat"
        self._credential = credential
        self._key = bytes.fromhex(credential.signing_key)
        self._http = client or httpx.AsyncClient(timeout=15)
        self._started = started_at if started_at is not None else time.monotonic()
        self._base = f"{api_url.rstrip('/')}/api/connectors"
        self._last_ts = {"poll": 0, "state": 0, "keys": 0, "disc_poll": 0, "disc_up": 0}

    def _next_ts(self, endpoint: str) -> int:
        """Strictly increasing per endpoint, as the API requires, even within one second."""
        ts = max(proto.epoch(), self._last_ts[endpoint] + 1)
        self._last_ts[endpoint] = ts
        return ts

    async def _post_signed(self, path: str, body: dict[str, object]) -> dict[str, object]:
        try:
            response = await self._http.post(f"{self._base}{path}", json=body)
        except httpx.HTTPError as exc:
            raise CloudError(f"{path} failed: {exc.__class__.__name__}") from exc
        if response.status_code in (429,) or response.status_code >= 500:
            raise CloudError(f"{path} unavailable (HTTP {response.status_code})")
        if response.status_code != 200:
            raise CloudRejected(f"{path} refused with HTTP {response.status_code}")
        data: dict[str, object] = response.json()
        return data

    async def poll_commands(self) -> list[proto.RelayedCommand]:
        """Fetch commands waiting for this site. Each is delivered once and still verified."""
        poll = proto.sign_request(
            self._key,
            proto.CommandPoll(connector_id=self._credential.connector_id, ts=self._next_ts("poll")),
        )
        reply = proto.CommandPollReply.model_validate(
            await self._post_signed("/commands/poll", poll.model_dump(mode="json"))
        )
        rejection = proto.verify_response(
            self._key,
            reply,
            expected_connector_id=self._credential.connector_id,
            request_ts=poll.ts,
        )
        if rejection is not None:
            raise CloudError(f"poll reply rejected: {rejection.value}")
        return reply.commands

    async def poll_discovery(self) -> list[proto.DiscoveryRequest]:
        """Scan requests the cloud owes this site. The reply is signed, so only the cloud can
        make the connector probe the network."""
        poll = proto.sign_request(
            self._key,
            proto.DiscoveryPoll(
                connector_id=self._credential.connector_id, ts=self._next_ts("disc_poll")
            ),
        )
        reply = proto.DiscoveryPollReply.model_validate(
            await self._post_signed("/discovery/poll", poll.model_dump(mode="json"))
        )
        rejection = proto.verify_response(
            self._key,
            reply,
            expected_connector_id=self._credential.connector_id,
            request_ts=poll.ts,
        )
        if rejection is not None:
            raise CloudError(f"discovery reply rejected: {rejection.value}")
        return reply.requests

    async def upload_discovery_results(
        self, request_id: str, items: list[proto.DiscoveredItem]
    ) -> int:
        """Send what a scan found. Returns how many entries the cloud accepted."""
        results = proto.sign_request(
            self._key,
            proto.DiscoveryResults(
                connector_id=self._credential.connector_id,
                ts=self._next_ts("disc_up"),
                request_id=request_id,
                items=items[: proto.MAX_DISCOVERY_RESULTS],
            ),
        )
        receipt = proto.DiscoveryReceipt.model_validate(
            await self._post_signed("/discovery/results", results.model_dump(mode="json"))
        )
        rejection = proto.verify_response(
            self._key,
            receipt,
            expected_connector_id=self._credential.connector_id,
            request_ts=results.ts,
        )
        if rejection is not None:
            raise CloudError(f"discovery receipt rejected: {rejection.value}")
        return receipt.accepted

    async def upload_state(self, items: list[StateItem]) -> None:
        """Send queued device state. Raises on failure so the queue keeps the batch."""
        uploads: list[proto.StateUpload] = []
        for item in items:
            try:
                text = item.payload.decode()
            except UnicodeDecodeError:
                continue  # device state is JSON text; binary cannot be a valid report
            uploads.append(
                proto.StateUpload(
                    topic=topics.topic(item.org_id, item.device_id, item.leaf),
                    payload=text,
                    received_at=item.received_at,
                )
            )
        batch = proto.sign_request(
            self._key,
            proto.StateBatch(
                connector_id=self._credential.connector_id,
                ts=self._next_ts("state"),
                items=uploads,
            ),
        )
        receipt = proto.StateReceipt.model_validate(
            await self._post_signed("/state", batch.model_dump(mode="json"))
        )
        rejection = proto.verify_response(
            self._key,
            receipt,
            expected_connector_id=self._credential.connector_id,
            request_ts=batch.ts,
        )
        if rejection is not None:
            raise CloudError(f"state receipt rejected: {rejection.value}")

    async def upload_frame(
        self, source_id: str, jpeg: bytes, captured_at: float, motion: float = 0.0
    ) -> None:
        """Signed at send time, so a frame held through an outage still passes the clock check."""
        ts = proto.epoch()
        signature = proto.frame_signature(
            self._key,
            connector_id=self._credential.connector_id,
            source_id=source_id,
            ts=ts,
            body=jpeg,
            motion=motion,
        )
        headers = {
            proto.FRAME_HEADER_CONNECTOR: self._credential.connector_id,
            proto.FRAME_HEADER_TS: str(ts),
            proto.FRAME_HEADER_SIGNATURE: signature,
            proto.FRAME_HEADER_MOTION: str(round(motion, 4)),
            proto.FRAME_HEADER_SHA256: hashlib.sha256(jpeg).hexdigest(),
            "content-type": "image/jpeg",
        }
        try:
            response = await self._http.post(
                f"{self._base}/frames/{source_id}", content=jpeg, headers=headers
            )
        except httpx.HTTPError as exc:
            raise CloudError(f"frame upload failed: {exc.__class__.__name__}") from exc
        if response.status_code == 429 or response.status_code >= 500:
            raise CloudError(f"frame upload unavailable (HTTP {response.status_code})")
        if response.status_code >= 400:
            raise CloudRejected(f"frame upload refused with HTTP {response.status_code}")

    async def upload_clip(
        self,
        source_id: str,
        frames: list[bytes],
        captured_at: float,
        event_id: str | None = None,
    ) -> None:
        """Mux the frames into an MP4 and upload it, signed over its SHA-256 like a frame.

        Raises ``CloudRejected`` when no muxer is configured or muxing fails, so the caller can
        fall back to the newest frame.
        """
        if self._muxer is None or not frames:
            raise CloudRejected("clip upload not configured")
        try:
            clip = await self._muxer.mux(frames)
        except ClipMuxError as exc:
            raise CloudRejected(f"clip mux failed: {exc}") from exc
        if len(clip) > proto.MAX_CLIP_BYTES:
            raise CloudRejected("clip larger than the cloud accepts")
        ts = proto.epoch()
        digest = hashlib.sha256(clip).hexdigest()
        headers = {
            proto.FRAME_HEADER_CONNECTOR: self._credential.connector_id,
            proto.FRAME_HEADER_TS: str(ts),
            proto.FRAME_HEADER_SIGNATURE: proto.clip_signature_for_digest(
                self._key,
                connector_id=self._credential.connector_id,
                source_id=source_id,
                ts=ts,
                sha256=digest,
                event_id=event_id,
            ),
            proto.FRAME_HEADER_SHA256: digest,
            "content-type": "video/mp4",
        }
        if event_id:
            headers[proto.CLIP_HEADER_EVENT] = event_id
        try:
            response = await self._http.post(
                f"{self._base}/clips/{source_id}", content=clip, headers=headers
            )
        except httpx.HTTPError as exc:
            raise CloudError(f"clip upload failed: {exc.__class__.__name__}") from exc
        if response.status_code == 429 or response.status_code >= 500:
            raise CloudError(f"clip upload unavailable (HTTP {response.status_code})")
        if response.status_code >= 400:
            raise CloudRejected(f"clip upload refused with HTTP {response.status_code}")

    async def fetch_device_keys(self) -> dict[str, list[bytes] | VerifierKeys]:
        """Fetch and open the device keys sealed for this connector, page by page.

        Returns ``{device_id: [current, previous?]}`` for a device that only has the legacy
        key. A device with key ids, a pushed key or Ed25519 keys gets a ``VerifierKeys``.
        A key that does not authenticate is skipped. Keys are never logged and the caller
        keeps them in memory only.
        """
        result: dict[str, list[bytes] | VerifierKeys] = {}
        after = ""
        for _ in range(1000):  # hard bound on pages
            request = proto.sign_request(
                self._key,
                proto.DeviceKeysRequest(
                    connector_id=self._credential.connector_id,
                    ts=self._next_ts("keys"),
                    after=after,
                ),
            )
            reply = proto.DeviceKeysReply.model_validate(
                await self._post_signed("/device-keys", request.model_dump(mode="json"))
            )
            rejection = proto.verify_response(
                self._key,
                reply,
                expected_connector_id=self._credential.connector_id,
                request_ts=request.ts,
            )
            if rejection is not None:
                raise CloudError(f"device keys reply rejected: {rejection.value}")
            for entry in reply.keys:
                current = proto.unwrap_device_key(
                    self._key,
                    entry.wrapped,
                    connector_id=self._credential.connector_id,
                    device_id=entry.device_id,
                    version=entry.version,
                )
                if current is None:
                    continue
                keys = [current]
                key_set = VerifierKeys(hmac=[HmacKey(entry.key_id, current)])
                if entry.previous_wrapped:
                    previous = proto.unwrap_device_key(
                        self._key,
                        entry.previous_wrapped,
                        connector_id=self._credential.connector_id,
                        device_id=entry.device_id,
                        version=entry.version,
                        slot="previous",
                    )
                    if previous is not None:
                        keys.append(previous)
                        key_set.hmac.append(HmacKey(entry.previous_key_id, previous))
                if entry.pending_wrapped and entry.pending_key_id:
                    pending = proto.unwrap_device_key(
                        self._key,
                        entry.pending_wrapped,
                        connector_id=self._credential.connector_id,
                        device_id=entry.device_id,
                        version=entry.version,
                        slot="pending",
                    )
                    if pending is not None:
                        key_set.hmac.append(HmacKey(entry.pending_key_id, pending))
                key_set.ed25519 = [
                    Ed25519Key(k.kid, bytes.fromhex(k.public_key)) for k in entry.command_keys
                ]
                key_set.require_ed25519 = entry.require_ed25519
                legacy = (
                    entry.key_id is None
                    and not entry.pending_wrapped
                    and not entry.command_keys
                    and not entry.require_ed25519
                )
                result[entry.device_id] = keys if legacy else key_set
            if reply.next_cursor is None:
                return result
            after = reply.next_cursor
        raise CloudError("device keys pagination did not end")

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
