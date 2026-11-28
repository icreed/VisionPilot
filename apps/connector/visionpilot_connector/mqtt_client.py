"""Local MQTT gateway client (``MqttGateway``) on aiomqtt.

Connects to the broker on the site LAN, subscribes only to this org's device report topics, and
buffers messages for ``poll``. ``publish`` fails when the broker is down: commands are never
buffered. ``aiomqtt`` is imported lazily (the ``mqtt`` extra); tests inject a fake module.

Not run against a real broker in this repository's CI.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import logging
from collections import deque
from types import ModuleType
from urllib.parse import urlsplit

from visionpilot_core.devices import topics

from .gateways import LocalMessage

log = logging.getLogger(__name__)


class BrokerUnavailable(RuntimeError):
    pass


def parse_broker_url(url: str) -> tuple[str, int, bool]:
    parts = urlsplit(url)
    tls = parts.scheme in ("mqtts", "ssl", "tls")
    if parts.scheme not in ("mqtt", "mqtts", "ssl", "tls", "tcp") or not parts.hostname:
        raise ValueError(f"unsupported local MQTT url: {url!r}")
    return parts.hostname, parts.port or (8883 if tls else 1883), tls


class AiomqttGateway:
    RECONNECT_SECONDS = 5.0

    def __init__(
        self,
        url: str,
        org_id: str,
        *,
        username: str | None = None,
        password: str | None = None,
        ca_file: str | None = None,
        buffer: int = 5000,
        module: ModuleType | None = None,
        reconnect_seconds: float | None = None,
    ) -> None:
        self._host, self._port, self._tls = parse_broker_url(url)
        self._org_id = org_id
        self._username = username
        self._password = password
        self._ca_file = ca_file
        self._messages: deque[LocalMessage] = deque(maxlen=buffer)
        self._module = module
        self._client: object | None = None
        self._task: asyncio.Task[None] | None = None
        self._reconnect = self.RECONNECT_SECONDS if reconnect_seconds is None else reconnect_seconds

    async def start(self) -> None:
        if self._module is None:
            try:
                self._module = importlib.import_module("aiomqtt")
            except ImportError as exc:
                raise BrokerUnavailable("install the 'mqtt' extra (aiomqtt)") from exc
        self._task = asyncio.create_task(self._run(), name="local-mqtt")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _run(self) -> None:
        module = self._module
        assert module is not None
        tls = module.TLSParameters(ca_certs=self._ca_file) if self._tls else None
        patterns = [
            f"{topics.ROOT}/{self._org_id}/+/{leaf}" for leaf in topics.DEVICE_PUBLISH_LEAVES
        ]
        while True:
            try:
                async with module.Client(
                    hostname=self._host,
                    port=self._port,
                    username=self._username,
                    password=self._password,
                    tls_params=tls,
                    identifier="vp-connector",
                ) as client:
                    for pattern in patterns:
                        await client.subscribe(pattern, qos=1)
                    self._client = client
                    async for message in client.messages:
                        self._messages.append(
                            LocalMessage(str(message.topic), bytes(message.payload))
                        )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - keep reconnecting; devices keep publishing
                log.warning("local broker connection lost: %s", exc.__class__.__name__)
            finally:
                self._client = None
            await asyncio.sleep(self._reconnect)

    async def poll(self) -> list[LocalMessage]:
        drained = list(self._messages)
        self._messages.clear()
        return drained

    async def publish(self, topic: str, payload: bytes) -> None:
        client = self._client
        if client is None:
            raise BrokerUnavailable("local broker not connected")
        try:
            await client.publish(topic, payload, qos=1)  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001
            raise BrokerUnavailable(exc.__class__.__name__) from exc
