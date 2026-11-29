"""MQTT transport for the device platform.

The service code depends on the small :class:`MqttTransport` protocol, not on a client library.
Two implementations:

- :class:`FakeTransport` keeps everything in memory. Tests use it (there is no broker in the
  sandbox), and it can simulate a device by injecting inbound messages.
- :class:`AiomqttTransport` talks to a real broker. ``aiomqtt`` is imported lazily so the API
  still starts, and tests still run, where the package is not installed.

The API connects as the platform user, the only principal allowed to publish to ``cmd`` topics
(see ``infra/mosquitto``).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlsplit

from visionpilot_core.devices.topics import PLATFORM_SUBSCRIPTIONS

log = logging.getLogger(__name__)

InboundHandler = Callable[[str, bytes], Awaitable[None]]


class MqttUnavailable(RuntimeError):
    """No broker connection right now. Commands fail instead of queueing."""


class MqttTransport(Protocol):
    def set_handler(self, handler: InboundHandler) -> None: ...

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def publish(
        self, topic: str, payload: bytes, *, qos: int = 1, retain: bool = False
    ) -> None: ...


@dataclass(slots=True)
class Published:
    topic: str
    payload: bytes
    qos: int
    retain: bool


class FakeTransport:
    """In-memory broker stand-in.

    ``hooks`` run after each publish, which is how a test plays the device: the hook receives
    the published message and may call :meth:`inject` with a reply.
    """

    def __init__(self) -> None:
        self.published: list[Published] = []
        self.hooks: list[Callable[[Published], Awaitable[None]]] = []
        self.connected = True
        self._handler: InboundHandler | None = None

    def set_handler(self, handler: InboundHandler) -> None:
        self._handler = handler

    async def start(self) -> None:
        self.connected = True

    async def stop(self) -> None:
        self.connected = False

    async def publish(
        self, topic: str, payload: bytes, *, qos: int = 1, retain: bool = False
    ) -> None:
        if not self.connected:
            raise MqttUnavailable("broker not connected")
        message = Published(topic, payload, qos, retain)
        self.published.append(message)
        for hook in list(self.hooks):
            # Detached, as a real device replies after publish returns.
            asyncio.ensure_future(hook(message))

    async def inject(self, topic: str, payload: bytes) -> None:
        """Deliver an inbound message as if the broker received it from a device."""
        if self._handler is None:
            raise RuntimeError("no handler registered")
        await self._handler(topic, payload)


def _parse_url(url: str) -> tuple[str, int, bool]:
    parts = urlsplit(url)
    tls = parts.scheme in ("mqtts", "ssl", "tls")
    if parts.scheme not in ("mqtt", "mqtts", "ssl", "tls", "tcp") or not parts.hostname:
        raise ValueError(f"unsupported MQTT_URL: {url!r}")
    return parts.hostname, parts.port or (8883 if tls else 1883), tls


class AiomqttTransport:
    """Reconnecting aiomqtt client. Subscribes to every device-to-cloud topic."""

    RECONNECT_SECONDS = 5.0

    def __init__(
        self,
        url: str,
        *,
        username: str | None = None,
        password: str | None = None,
        ca_file: str | None = None,
    ) -> None:
        self._host, self._port, self._tls = _parse_url(url)
        self._username = username or None
        self._password = password or None
        self._ca_file = ca_file or None
        self._handler: InboundHandler | None = None
        self._client: Any = None
        self._task: asyncio.Task[None] | None = None

    def set_handler(self, handler: InboundHandler) -> None:
        self._handler = handler

    @property
    def connected(self) -> bool:
        return self._client is not None

    async def start(self) -> None:
        try:
            import aiomqtt  # noqa: F401
        except ImportError as exc:
            raise MqttUnavailable("aiomqtt is not installed") from exc
        self._task = asyncio.create_task(self._run(), name="mqtt-bridge")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        self._client = None

    async def _run(self) -> None:
        import aiomqtt

        tls_params = aiomqtt.TLSParameters(ca_certs=self._ca_file) if self._tls else None
        while True:
            try:
                async with aiomqtt.Client(
                    hostname=self._host,
                    port=self._port,
                    username=self._username,
                    password=self._password,
                    tls_params=tls_params,
                    identifier="vp-platform",
                ) as client:
                    for pattern in PLATFORM_SUBSCRIPTIONS:
                        await client.subscribe(pattern, qos=1)
                    self._client = client
                    log.info("mqtt connected to %s:%d", self._host, self._port)
                    async for message in client.messages:
                        if self._handler is not None:
                            try:
                                await self._handler(str(message.topic), bytes(message.payload))
                            except Exception as exc:  # noqa: BLE001 - one bad message must not drop the link
                                log.error("mqtt handler failed on %s: %s", message.topic, exc)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.error("mqtt connection lost: %s", exc)
            finally:
                self._client = None
            await asyncio.sleep(self.RECONNECT_SECONDS)

    async def publish(
        self, topic: str, payload: bytes, *, qos: int = 1, retain: bool = False
    ) -> None:
        client = self._client
        if client is None:
            raise MqttUnavailable("broker not connected")
        try:
            await client.publish(topic, payload, qos=qos, retain=retain)
        except Exception as exc:  # noqa: BLE001
            raise MqttUnavailable(str(exc)) from exc
