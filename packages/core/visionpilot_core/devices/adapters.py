"""Third-party device adapters: Shelly (Gen2), Tasmota, Home Assistant, generic webhook.

Adapters are pure. They turn "set this switch to on for N seconds" into an :class:`HttpRequest`
and turn the HTTP response into an :class:`AdapterResult`. Sending is delegated to an
:class:`HttpSender` supplied by the API, which is where the SSRF guard lives: the sender must
validate the URL against ``netguard`` (public addresses only, DNS pinned, no redirects) and
raise :class:`UnsafeTarget` otherwise. Keeping I/O out of here makes every adapter testable
with plain data and guarantees no adapter can bypass the guard by opening its own socket.

Consequence of the guard: the cloud can only reach third-party devices that are exposed on a
public HTTPS address (Home Assistant Cloud, a reverse proxy, a vendor cloud URL). Devices on a
home LAN are driven through the on-site connector (planned), not from the cloud.

Third-party devices have a lower trust tier than our own relay: success means the device
answered 2xx and, where the API reports it, the state matches. There is no signed ack.
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, ClassVar, Protocol
from urllib.parse import quote, urlsplit

from ..enums import DeviceKind


class UnsafeTarget(Exception):
    """The sender refused the URL (SSRF guard). Permanent."""


@dataclass(slots=True)
class HttpRequest:
    method: str
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes | None = None


@dataclass(slots=True)
class HttpResponse:
    status: int
    body: bytes = b""


class HttpSender(Protocol):
    async def __call__(self, request: HttpRequest) -> HttpResponse: ...


@dataclass(slots=True)
class AdapterResult:
    ok: bool
    state: bool | None = None
    error: str | None = None
    retryable: bool = True


class AdapterConfigError(ValueError):
    pass


def _json_or_none(body: bytes) -> Any:
    try:
        return json.loads(body)
    except ValueError:
        return None


def _status_result(response: HttpResponse) -> AdapterResult | None:
    """Shared status mapping. ``None`` means 2xx and the caller should read the body."""
    if 200 <= response.status < 300:
        return None
    if response.status in (401, 403):
        return AdapterResult(False, error="Device rejected the credentials", retryable=False)
    if response.status == 404:
        return AdapterResult(False, error="Device endpoint not found", retryable=False)
    retryable = response.status == 429 or response.status >= 500
    return AdapterResult(
        False, error=f"Device answered HTTP {response.status}", retryable=retryable
    )


def _base(address: str) -> str:
    return address.rstrip("/")


class Adapter(ABC):
    kind: ClassVar[DeviceKind]

    def validate_config(self, address: str, config: dict[str, Any]) -> None:
        """Raise :class:`AdapterConfigError` for an unusable registration."""
        if urlsplit(address).scheme != "https":
            raise AdapterConfigError("address must be an https URL")

    @abstractmethod
    def build_request(
        self,
        address: str,
        config: dict[str, Any],
        secret: str | None,
        state: bool,
        duration_s: int | None,
    ) -> HttpRequest: ...

    @abstractmethod
    def interpret(
        self, response: HttpResponse, config: dict[str, Any], state: bool
    ) -> AdapterResult: ...

    async def set_state(
        self,
        sender: HttpSender,
        address: str,
        config: dict[str, Any],
        secret: str | None,
        state: bool,
        duration_s: int | None,
    ) -> AdapterResult:
        request = self.build_request(address, config, secret, state, duration_s)
        try:
            response = await sender(request)
        except UnsafeTarget as exc:
            return AdapterResult(False, error=f"Blocked target: {exc}", retryable=False)
        except Exception as exc:  # noqa: BLE001 - network errors vary by client library
            return AdapterResult(False, error=f"Device unreachable: {type(exc).__name__}")
        return self.interpret(response, config, state)


class ShellyGen2Adapter(Adapter):
    """Shelly Gen2+ RPC: ``Switch.Set`` with ``toggle_after`` as the device-side timer."""

    kind = DeviceKind.SHELLY

    def build_request(self, address, config, secret, state, duration_s):  # noqa: ANN001, ANN201
        channel = int(config.get("channel", 0))
        query = f"id={channel}&on={'true' if state else 'false'}"
        if state and duration_s:
            query += f"&toggle_after={duration_s}"
        headers = {"Authorization": f"Bearer {secret}"} if secret else {}
        return HttpRequest("GET", f"{_base(address)}/rpc/Switch.Set?{query}", headers)

    def interpret(self, response, config, state):  # noqa: ANN001, ANN201
        failure = _status_result(response)
        if failure:
            return failure
        # Switch.Set answers {"was_on": bool}: the previous state, so it cannot confirm the
        # new one. A 2xx is the strongest signal the API gives.
        return AdapterResult(True, state=state)


class TasmotaAdapter(Adapter):
    """Tasmota HTTP ``/cm`` command. ``PulseTime`` is the device-side auto-off timer."""

    kind = DeviceKind.TASMOTA

    @staticmethod
    def pulse_time(duration_s: int) -> int:
        # Tasmota: 1..111 are tenths of a second, 112..64900 are (value - 100) seconds.
        return duration_s * 10 if duration_s <= 11 else min(duration_s + 100, 64_900)

    def build_request(self, address, config, secret, state, duration_s):  # noqa: ANN001, ANN201
        relay = int(config.get("relay", 1))
        if state:
            pulse = self.pulse_time(duration_s) if duration_s else 0
            command = f"Backlog PulseTime{relay} {pulse}; Power{relay} On"
        else:
            command = f"Backlog PulseTime{relay} 0; Power{relay} Off"
        headers = {}
        if secret:
            import base64

            token = base64.b64encode(f"admin:{secret}".encode()).decode()
            headers["Authorization"] = f"Basic {token}"
        return HttpRequest("GET", f"{_base(address)}/cm?cmnd={quote(command)}", headers)

    def interpret(self, response, config, state):  # noqa: ANN001, ANN201
        failure = _status_result(response)
        if failure:
            return failure
        data = _json_or_none(response.body)
        if isinstance(data, dict):
            relay = int(config.get("relay", 1))
            value = data.get(f"POWER{relay}", data.get("POWER"))
            if isinstance(value, str):
                reported = value.upper() == "ON"
                if reported != state:
                    return AdapterResult(False, state=reported, error="Device state mismatch")
                return AdapterResult(True, state=reported)
        return AdapterResult(True, state=state)


class HomeAssistantAdapter(Adapter):
    """Home Assistant REST: ``POST /api/services/switch/turn_on`` with a long-lived token.

    HA has no per-call timer for a plain switch, so the platform schedules the auto-off
    itself for every third-party device (see ``revert_at`` on commands).
    """

    kind = DeviceKind.HOME_ASSISTANT

    def validate_config(self, address, config):  # noqa: ANN001, ANN201
        super().validate_config(address, config)
        entity = config.get("entity_id")
        if not isinstance(entity, str) or "." not in entity:
            raise AdapterConfigError("config.entity_id is required, for example switch.siren")
        if entity.split(".")[0] not in ("switch", "light", "input_boolean"):
            raise AdapterConfigError("entity_id must be a switch, light or input_boolean")

    def build_request(self, address, config, secret, state, duration_s):  # noqa: ANN001, ANN201
        entity = str(config["entity_id"])
        domain = entity.split(".")[0]
        service = "turn_on" if state else "turn_off"
        headers = {"Content-Type": "application/json"}
        if secret:
            headers["Authorization"] = f"Bearer {secret}"
        return HttpRequest(
            "POST",
            f"{_base(address)}/api/services/{domain}/{service}",
            headers,
            json.dumps({"entity_id": entity}).encode(),
        )

    def interpret(self, response, config, state):  # noqa: ANN001, ANN201
        failure = _status_result(response)
        if failure:
            return failure
        data = _json_or_none(response.body)
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict) and item.get("entity_id") == config.get("entity_id"):
                    reported = item.get("state") == "on"
                    if reported != state:
                        return AdapterResult(False, state=reported, error="Device state mismatch")
                    return AdapterResult(True, state=reported)
        return AdapterResult(True, state=state)


class WebhookAdapter(Adapter):
    """Generic HTTP. Placeholders ``{{state}}`` (on/off), ``{{state_bool}}`` and
    ``{{duration_s}}`` are substituted in the URL and body. Only 2xx counts as success."""

    kind = DeviceKind.WEBHOOK

    ALLOWED_METHODS = ("GET", "POST", "PUT")

    def validate_config(self, address, config):  # noqa: ANN001, ANN201
        super().validate_config(address, config)
        if str(config.get("method", "POST")).upper() not in self.ALLOWED_METHODS:
            raise AdapterConfigError("method must be GET, POST or PUT")
        headers = config.get("headers", {})
        if not isinstance(headers, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in headers.items()
        ):
            raise AdapterConfigError("headers must be a map of strings")
        if any(k.lower() in ("host", "content-length", "transfer-encoding") for k in headers):
            raise AdapterConfigError("headers must not override Host or framing headers")

    @staticmethod
    def render(template: str, state: bool, duration_s: int | None) -> str:
        return (
            template.replace("{{state}}", "on" if state else "off")
            .replace("{{state_bool}}", "true" if state else "false")
            .replace("{{duration_s}}", str(duration_s or 0))
        )

    def build_request(self, address, config, secret, state, duration_s):  # noqa: ANN001, ANN201
        method = str(config.get("method", "POST")).upper()
        headers = {str(k): str(v) for k, v in dict(config.get("headers", {})).items()}
        if secret:
            headers[str(config.get("auth_header", "Authorization"))] = secret
        body = None
        template = config.get("body_template")
        if method != "GET" and isinstance(template, str):
            body = self.render(template, state, duration_s).encode()
            headers.setdefault("Content-Type", str(config.get("content_type", "application/json")))
        return HttpRequest(method, self.render(address, state, duration_s), headers, body)

    def interpret(self, response, config, state):  # noqa: ANN001, ANN201
        failure = _status_result(response)
        return failure or AdapterResult(True, state=state)


_ADAPTERS: dict[DeviceKind, Adapter] = {
    a.kind: a
    for a in (ShellyGen2Adapter(), TasmotaAdapter(), HomeAssistantAdapter(), WebhookAdapter())
}


def get_adapter(kind: DeviceKind) -> Adapter | None:
    return _ADAPTERS.get(kind)
