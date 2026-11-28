"""Cloud client against a mock transport: signed replies are required, claim stores a 0600 file."""

from __future__ import annotations

import stat

import httpx
import pytest
from visionpilot_core import connector as proto

from visionpilot_connector.cloud import CloudClient, CloudError, claim
from visionpilot_connector.config import Credential, Settings, load_credential, save_credential

KEY_HEX = "33" * 32
CRED = Credential(connector_id="con_1", signing_key=KEY_HEX)


def _client(handler) -> httpx.AsyncClient:  # noqa: ANN001
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_claim_returns_credential() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/connectors/claim"
        return httpx.Response(
            200, json={"connectorId": "con_1", "signingKey": KEY_HEX, "heartbeatIntervalS": 30}
        )

    credential = await claim("https://api.example.com", "t" * 30, client=_client(handler))
    assert credential.connector_id == "con_1"


async def test_claim_refusal_raises() -> None:
    with pytest.raises(CloudError):
        await claim("https://x", "t" * 30, client=_client(lambda r: httpx.Response(404)))


async def test_heartbeat_accepts_a_correctly_signed_reply() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        beat = proto.ConnectorHeartbeat.model_validate_json(request.content)
        assert (
            proto.verify_heartbeat(bytes.fromhex(KEY_HEX), beat, expected_connector_id="con_1")
            is None
        )
        reply = proto.build_reply(
            bytes.fromhex(KEY_HEX), connector_id="con_1", request_ts=beat.ts, sources=[]
        )
        return httpx.Response(200, json=reply.model_dump(mode="json"))

    cloud = CloudClient("https://api.example.com", CRED, client=_client(handler))
    reply = await cloud.heartbeat(queue_depth=0, capabilities=["rtsp_relay"])
    assert reply.connector_id == "con_1"


async def test_heartbeat_rejects_reply_signed_with_another_key() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        beat = proto.ConnectorHeartbeat.model_validate_json(request.content)
        reply = proto.build_reply(
            bytes.fromhex("44" * 32), connector_id="con_1", request_ts=beat.ts, sources=[]
        )
        return httpx.Response(200, json=reply.model_dump(mode="json"))

    cloud = CloudClient("https://api.example.com", CRED, client=_client(handler))
    with pytest.raises(CloudError):
        await cloud.heartbeat(queue_depth=0, capabilities=[])


async def test_heartbeat_http_error_raises() -> None:
    cloud = CloudClient("https://x", CRED, client=_client(lambda r: httpx.Response(401)))
    with pytest.raises(CloudError):
        await cloud.heartbeat(queue_depth=0, capabilities=[])


def test_credential_file_is_private(tmp_path) -> None:  # noqa: ANN001
    settings = Settings(STATE_DIR=tmp_path)
    save_credential(settings, CRED)
    path = tmp_path / "credential.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert load_credential(settings) == CRED
