"""Closing a live broker connection.

Mosquitto re-reads ``passwd`` and ``acl`` on reload but does not drop sessions that were
authenticated under the old files, so revoking a credential does not by itself cut a connected
device off. :class:`BrokerControl` is the one call the platform needs: close the connection of
this client id. Implementations:

- :class:`FakeBrokerControl` for tests.
- :class:`CommandBrokerControl` runs an operator supplied argument list (never a shell) with the
  client id substituted, for example ``mosquitto_ctrl`` against the dynamic-security plugin
  (``dynsec disableClient``), or a script that calls EMQX's kick API.

Not exercised against a real broker in the sandbox (docs/VERIFICATION.md).
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Protocol

log = logging.getLogger(__name__)

#: Device ids are ``dev_`` plus hex. Anything else is refused before it reaches a command line.
_CLIENT_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
PLACEHOLDER = "{client_id}"


class BrokerControl(Protocol):
    async def disconnect(self, client_id: str) -> bool:
        """Close the live connection of ``client_id``. True when the broker confirmed."""
        ...


class FakeBrokerControl:
    def __init__(self, *, succeed: bool = True) -> None:
        self.succeed = succeed
        self.disconnected: list[str] = []

    async def disconnect(self, client_id: str) -> bool:
        self.disconnected.append(client_id)
        return self.succeed


class CommandBrokerControl:
    def __init__(self, command: list[str], timeout: float = 15.0) -> None:
        if not any(PLACEHOLDER in part for part in command):
            raise ValueError(f"disconnect command must contain {PLACEHOLDER}")
        self.command = command
        self.timeout = timeout

    async def disconnect(self, client_id: str) -> bool:
        if not _CLIENT_ID.fullmatch(client_id):
            log.error("refusing to disconnect an invalid client id")
            return False
        argv = [part.replace(PLACEHOLDER, client_id) for part in self.command]
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
            )
            return await asyncio.wait_for(proc.wait(), timeout=self.timeout) == 0
        except (OSError, TimeoutError) as exc:
            log.error("broker disconnect command failed: %s", type(exc).__name__)
            return False
