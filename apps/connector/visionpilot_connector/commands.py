"""Verify device commands before forwarding them. Never queues, never replays.

The connector holds a key for each device it may command (``Settings.DEVICE_KEYS_FILE``). A
command is checked exactly the way the device checks it (``verify_command``: signature, device
id, expiry, nonce) and is forwarded only if it passes. A rejected or unknown-device command is
dropped. There is no buffer: a command that cannot be delivered now is lost, because a stale
actuation command is dangerous and commands expire after seconds anyway.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Protocol

from visionpilot_core.devices import protocol, topics
from visionpilot_core.devices.command_keys import HmacKey, VerifierKeys
from visionpilot_core.devices.protocol import NonceWindow, Rejection

log = logging.getLogger(__name__)


class DeviceSink(Protocol):
    """Where a verified command goes (local MQTT publish, BLE write)."""

    async def deliver(self, device_id: str, payload: bytes) -> None: ...


class CommandForwarder:
    def __init__(self, keys: dict[str, bytes], sink: DeviceSink) -> None:
        # More than one HMAC key per device only during a rotation overlap. A device on
        # Ed25519 has public keys here and refuses HMAC (``require_ed25519``).
        self._keys: dict[str, VerifierKeys] = {d: VerifierKeys.legacy(k) for d, k in keys.items()}
        self._sink = sink
        self._nonces = {device_id: NonceWindow() for device_id in keys}

    def update_keys(self, keys: dict[str, list[bytes] | VerifierKeys]) -> None:
        """Replace the keys of the given devices (from the cloud). Held in memory only."""
        for device_id, device_keys in keys.items():
            if isinstance(device_keys, VerifierKeys):
                if not device_keys.hmac and not device_keys.ed25519:
                    continue
                self._keys[device_id] = device_keys
            else:
                if not device_keys:
                    continue
                self._keys[device_id] = VerifierKeys(
                    hmac=[HmacKey(None, key) for key in device_keys]
                )
            self._nonces.setdefault(device_id, NonceWindow())

    def forget(self, device_ids: set[str]) -> None:
        """Drop devices the cloud no longer lists (revoked or unbound)."""
        for device_id in device_ids:
            self._keys.pop(device_id, None)
            self._nonces.pop(device_id, None)

    def device_ids(self) -> set[str]:
        return set(self._keys)

    async def handle(self, raw: bytes | str, *, now: datetime | None = None) -> Rejection | None:
        """Return ``None`` when forwarded, otherwise why it was dropped."""
        envelope = protocol.parse_command(raw)
        if envelope is None:
            return Rejection.MALFORMED
        keys = self._keys.get(envelope.device_id)
        if keys is None:
            # Unknown device: cannot verify, so it is not forwarded. Same answer as a bad key.
            return Rejection.BAD_SIGNATURE
        rejection = protocol.verify_command(
            keys,
            envelope,
            expected_device_id=envelope.device_id,
            nonces=self._nonces[envelope.device_id],
            now=now,
        )
        if rejection is not None:
            log.warning("dropped command %s: %s", envelope.command_id, rejection.value)
            return rejection
        payload = raw if isinstance(raw, bytes) else raw.encode()
        await self._sink.deliver(envelope.device_id, payload)
        return None


def command_topic(org_id: str, device_id: str) -> str:
    return topics.cmd_topic(org_id, device_id)
