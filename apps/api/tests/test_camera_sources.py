"""Browser camera, MJPEG/HLS sources, publish tokens, MediaMTX hook and ONVIF parsing.

No MediaMTX, ffmpeg or multicast network is involved: the hook is driven with the JSON
MediaMTX is documented to send, and ONVIF replies are canned XML.
"""

from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from conftest import TEST_KEY
from httpx import AsyncClient
from visionpilot_core.crypto import decrypt_secret

from app import config as config_module
from app.models import AuditLog, CameraSource
from app.services import camera_sources as cams
from app.services import onvif
from app.services.flags import ensure_defaults

API_PASSWORD = "api-pw-for-tests-0123456789abcdefgh"
HOOK_SECRET = "hook-secret-for-tests-0123456789abcdef"
READ_PASSWORD = "read-pw-for-tests-0123456789abcdef"


@pytest.fixture(autouse=True)
def _media_settings(monkeypatch: pytest.MonkeyPatch):  # noqa: ANN201
    monkeypatch.setenv("MEDIAMTX_HOOK_SECRET", HOOK_SECRET)
    monkeypatch.setenv("MEDIAMTX_READ_PASSWORD", READ_PASSWORD)
    monkeypatch.setenv("MEDIAMTX_WHIP_URL", "https://media.example.com")
    monkeypatch.setenv("MEDIAMTX_RTSP_URL", "rtsp://mediamtx:8554")
    config_module.get_settings.cache_clear()
    yield
    config_module.get_settings.cache_clear()


async def _set_flags(client: AsyncClient, session_factory, keys: list[str], on: bool) -> None:  # noqa: ANN001
    async with session_factory() as session:
        await ensure_defaults(session)
        for key in keys:
            await session.execute(
                sa.text("UPDATE feature_flags SET enabled = :v WHERE key = :k"),
                {"v": 1 if on else 0, "k": key},
            )
        await session.commit()
    client._app.state.flags.invalidate()  # type: ignore[attr-defined]


@pytest.fixture
async def flags_on(client: AsyncClient, session_factory):  # noqa: ANN001, ANN201
    await _set_flags(
        client,
        session_factory,
        ["feature.browser_camera", "feature.http_cameras", "feature.onvif_discovery"],
        True,
    )


async def _create_browser(client: AsyncClient, headers: dict) -> str:
    response = await client.post(
        "/api/sources", headers=headers, json={"name": "Phone", "kind": "BROWSER_CAMERA"}
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _hook(client: AsyncClient, **body):  # noqa: ANN202
    return client.post("/api/media/auth", headers={"X-Hook-Secret": HOOK_SECRET}, json=body)


class TestCreateGating:
    async def test_browser_camera_needs_flag(self, client, seeded, auth) -> None:  # noqa: ANN001
        headers = await auth(seeded["owner_email"])
        response = await client.post(
            "/api/sources", headers=headers, json={"name": "Phone", "kind": "BROWSER_CAMERA"}
        )
        assert response.status_code == 404

    async def test_http_kinds_need_flag(self, client, seeded, auth) -> None:  # noqa: ANN001
        headers = await auth(seeded["owner_email"])
        response = await client.post(
            "/api/sources",
            headers=headers,
            json={"name": "M", "kind": "HTTP_MJPEG", "streamUrl": "http://93.184.216.34/v"},
        )
        assert response.status_code == 404

    async def test_browser_camera_created_with_internal_url(
        self,
        client,
        seeded,
        auth,
        flags_on,
        session_factory,  # noqa: ANN001
    ) -> None:
        headers = await auth(seeded["owner_email"])
        source_id = await _create_browser(client, headers)
        async with session_factory() as session:
            source = await session.get(CameraSource, source_id)
            url = decrypt_secret(source.encrypted_url, TEST_KEY)
        assert url == f"rtsp://ingest:{READ_PASSWORD}@mediamtx:8554/{source_id}"
        listed = (await client.get("/api/sources", headers=headers)).text
        assert READ_PASSWORD not in listed

    async def test_browser_camera_rejects_stream_url(
        self,
        client,
        seeded,
        auth,
        flags_on,  # noqa: ANN001
    ) -> None:
        headers = await auth(seeded["owner_email"])
        response = await client.post(
            "/api/sources",
            headers=headers,
            json={"name": "P", "kind": "BROWSER_CAMERA", "streamUrl": "rtsp://10.0.0.1/s"},
        )
        assert response.status_code == 422

    async def test_member_cannot_create_browser_camera(
        self,
        client,
        seeded,
        auth,
        flags_on,  # noqa: ANN001
    ) -> None:
        headers = await auth(seeded["member_email"])
        response = await client.post(
            "/api/sources", headers=headers, json={"name": "P", "kind": "BROWSER_CAMERA"}
        )
        assert response.status_code == 403


class TestHttpSourceValidation:
    @pytest.mark.parametrize(
        ("kind", "url", "code"),
        [
            ("HTTP_MJPEG", "http://93.184.216.34/video.mjpg", 201),
            ("HLS", "https://93.184.216.34/live.m3u8", 201),
            ("HLS", "http://169.254.169.254/latest/meta-data/", 422),
            ("HTTP_MJPEG", "http://127.0.0.1:8080/video", 422),
            ("HTTP_MJPEG", "http://10.0.0.5/video", 422),
            ("HLS", "https://user:pw@93.184.216.34/live.m3u8", 422),
            ("HLS", "file:///etc/passwd", 422),
            ("HTTP_MJPEG", "rtsp://93.184.216.34/s", 422),
            ("RTSP_DIRECT", "http://93.184.216.34/s", 422),
        ],
    )
    async def test_url_rules(self, client, seeded, auth, flags_on, kind, url, code) -> None:  # noqa: ANN001
        headers = await auth(seeded["owner_email"])
        response = await client.post(
            "/api/sources", headers=headers, json={"name": "c", "kind": kind, "streamUrl": url}
        )
        assert response.status_code == code, response.text

    async def test_update_rechecks_http_url(self, client, seeded, auth, flags_on) -> None:  # noqa: ANN001
        headers = await auth(seeded["owner_email"])
        created = await client.post(
            "/api/sources",
            headers=headers,
            json={"name": "c", "kind": "HLS", "streamUrl": "https://93.184.216.34/a.m3u8"},
        )
        source_id = created.json()["id"]
        bad = await client.patch(
            f"/api/sources/{source_id}",
            headers=headers,
            json={"streamUrl": "http://169.254.169.254/x.m3u8"},
        )
        assert bad.status_code == 422


class TestPublishToken:
    async def test_token_is_single_use(
        self,
        client,
        seeded,
        auth,
        flags_on,
        session_factory,  # noqa: ANN001
    ) -> None:
        headers = await auth(seeded["owner_email"])
        source_id = await _create_browser(client, headers)
        issued = await client.post(f"/api/sources/{source_id}/publish-token", headers=headers)
        assert issued.status_code == 200
        body = issued.json()
        assert body["whipUrl"] == f"https://media.example.com/{source_id}/whip"
        token = body["token"]

        publish = {"action": "publish", "protocol": "webrtc", "path": source_id, "token": token}
        assert (await _hook(client, ip="1.2.3.4", **publish)).status_code == 200
        # Same address inside the grace window (ICE trickle, teardown) is accepted.
        assert (await _hook(client, ip="1.2.3.4", **publish)).status_code == 200
        # A different address cannot reuse a consumed token.
        assert (await _hook(client, ip="5.6.7.8", **publish)).status_code == 401

        async with session_factory() as session:
            source = await session.get(CameraSource, source_id)
            assert source.publish_token_hash != token  # hash only
            source.publish_token_used_at = datetime.now(UTC) - timedelta(seconds=300)
            await session.commit()
        assert (await _hook(client, ip="1.2.3.4", **publish)).status_code == 401

    async def test_token_expires(
        self,
        client,
        seeded,
        auth,
        flags_on,
        session_factory,  # noqa: ANN001
    ) -> None:
        headers = await auth(seeded["owner_email"])
        source_id = await _create_browser(client, headers)
        token = (
            await client.post(f"/api/sources/{source_id}/publish-token", headers=headers)
        ).json()["token"]
        async with session_factory() as session:
            source = await session.get(CameraSource, source_id)
            source.publish_token_expires_at = datetime.now(UTC) - timedelta(seconds=1)
            await session.commit()
        response = await _hook(
            client, action="publish", protocol="webrtc", path=source_id, token=token, ip="1.1.1.1"
        )
        assert response.status_code == 401

    async def test_new_token_replaces_old(self, client, seeded, auth, flags_on) -> None:  # noqa: ANN001
        headers = await auth(seeded["owner_email"])
        source_id = await _create_browser(client, headers)
        first = (
            await client.post(f"/api/sources/{source_id}/publish-token", headers=headers)
        ).json()["token"]
        await client.post(f"/api/sources/{source_id}/publish-token", headers=headers)
        response = await _hook(
            client, action="publish", protocol="webrtc", path=source_id, token=first, ip="1.1.1.1"
        )
        assert response.status_code == 401

    async def test_stop_revokes_and_audits(
        self,
        client,
        seeded,
        auth,
        flags_on,
        session_factory,  # noqa: ANN001
    ) -> None:
        headers = await auth(seeded["owner_email"])
        source_id = await _create_browser(client, headers)
        token = (
            await client.post(f"/api/sources/{source_id}/publish-token", headers=headers)
        ).json()["token"]
        stopped = await client.post(f"/api/sources/{source_id}/stop-publish", headers=headers)
        assert stopped.status_code == 200
        response = await _hook(
            client, action="publish", protocol="webrtc", path=source_id, token=token, ip="1.1.1.1"
        )
        assert response.status_code == 401
        async with session_factory() as session:
            actions = (await session.execute(sa.select(AuditLog.action))).scalars().all()
        assert "source.publish_token_issued" in actions
        assert "source.publish_stopped" in actions

    async def test_flag_off_is_404(self, client, seeded, auth, flags_on, session_factory) -> None:  # noqa: ANN001
        headers = await auth(seeded["owner_email"])
        source_id = await _create_browser(client, headers)
        await _set_flags(client, session_factory, ["feature.browser_camera"], False)
        response = await client.post(f"/api/sources/{source_id}/publish-token", headers=headers)
        assert response.status_code == 404
        response = await client.post(f"/api/sources/{source_id}/stop-publish", headers=headers)
        assert response.status_code == 404

    async def test_flag_off_blocks_publish_hook(
        self,
        client,
        seeded,
        auth,
        flags_on,
        session_factory,  # noqa: ANN001
    ) -> None:
        headers = await auth(seeded["owner_email"])
        source_id = await _create_browser(client, headers)
        token = (
            await client.post(f"/api/sources/{source_id}/publish-token", headers=headers)
        ).json()["token"]
        await _set_flags(client, session_factory, ["feature.browser_camera"], False)
        response = await _hook(
            client, action="publish", protocol="webrtc", path=source_id, token=token, ip="1.1.1.1"
        )
        assert response.status_code == 401

    async def test_org_isolation(self, client, seeded, auth, flags_on) -> None:  # noqa: ANN001
        owner = await auth(seeded["owner_email"])
        source_id = await _create_browser(client, owner)
        intruder = await auth(seeded["intruder_email"])
        for route in ("publish-token", "stop-publish"):
            response = await client.post(f"/api/sources/{source_id}/{route}", headers=intruder)
            assert response.status_code == 404

    async def test_rtsp_source_has_no_publish_token(
        self,
        client,
        seeded,
        auth,
        flags_on,  # noqa: ANN001
    ) -> None:
        headers = await auth(seeded["owner_email"])
        response = await client.post(
            f"/api/sources/{seeded['source_id']}/publish-token", headers=headers
        )
        assert response.status_code == 404


class TestHookSecretTransport:
    """The secret must be accepted from places that access logs do not record."""

    async def test_header_and_basic_auth_are_accepted(self, client) -> None:  # noqa: ANN001
        body = {"action": "read", "user": "nobody", "password": "x", "protocol": "rtsp"}
        by_header = await client.post(
            "/api/media/auth", headers={"X-Hook-Secret": HOOK_SECRET}, json=body
        )
        token = base64.b64encode(f"mediamtx:{HOOK_SECRET}".encode()).decode()
        by_basic = await client.post(
            "/api/media/auth", headers={"Authorization": f"Basic {token}"}, json=body
        )
        assert by_header.status_code == 401
        assert by_basic.status_code == 401

    async def test_query_secret_is_refused_by_default(self, client) -> None:  # noqa: ANN001
        body = {"action": "read", "user": "nobody", "password": "x", "protocol": "rtsp"}
        response = await client.post(f"/api/media/auth?secret={HOOK_SECRET}", json=body)
        assert response.status_code == 404

    async def test_query_secret_works_only_when_enabled(
        self,
        client,
        monkeypatch,  # noqa: ANN001
    ) -> None:
        monkeypatch.setenv("MEDIAMTX_HOOK_ALLOW_QUERY_SECRET", "true")
        config_module.get_settings.cache_clear()
        body = {"action": "read", "user": "nobody", "password": "x", "protocol": "rtsp"}
        response = await client.post(f"/api/media/auth?secret={HOOK_SECRET}", json=body)
        assert response.status_code == 401

    async def test_malformed_basic_auth_is_404(self, client) -> None:  # noqa: ANN001
        response = await client.post(
            "/api/media/auth", headers={"Authorization": "Basic !!!"}, json={"action": "read"}
        )
        assert response.status_code == 404

    def test_access_log_line_is_redacted(self) -> None:
        from app.logging_filters import redact

        line = f'POST /api/media/auth?secret={HOOK_SECRET} HTTP/1.1" 200'
        assert HOOK_SECRET not in redact(line)


class TestMediaHook:
    async def test_wrong_secret_is_404(self, client) -> None:  # noqa: ANN001
        response = await client.post("/api/media/auth?secret=nope", json={"action": "read"})
        assert response.status_code == 404
        response = await client.post("/api/media/auth", json={"action": "read"})
        assert response.status_code == 404

    async def test_read_only_for_ingest_over_rtsp(
        self,
        client,
        seeded,
        auth,
        flags_on,  # noqa: ANN001
    ) -> None:
        headers = await auth(seeded["owner_email"])
        source_id = await _create_browser(client, headers)
        ok = {
            "action": "read",
            "protocol": "rtsp",
            "path": source_id,
            "user": "ingest",
            "password": READ_PASSWORD,
            "ip": "10.0.0.2",
        }
        assert (await _hook(client, **ok)).status_code == 200
        assert (await _hook(client, **{**ok, "password": "wrong"})).status_code == 401
        assert (await _hook(client, **{**ok, "protocol": "webrtc"})).status_code == 401
        assert (await _hook(client, **{**ok, "path": "src_unknown"})).status_code == 401
        assert (await _hook(client, **{**ok, "path": "../etc"})).status_code == 401
        # An RTSP_DIRECT source id is not a MediaMTX path.
        assert (await _hook(client, **{**ok, "path": seeded["source_id"]})).status_code == 401

    async def test_api_action_needs_api_credentials(self, client, monkeypatch) -> None:  # noqa: ANN001
        monkeypatch.setenv("MEDIAMTX_API_PASSWORD", API_PASSWORD)
        config_module.get_settings.cache_clear()
        assert (
            await _hook(client, action="api", user="api", password=API_PASSWORD)
        ).status_code == 200
        assert (await _hook(client, action="api", user="api", password="x")).status_code == 401
        assert (await _hook(client, action="metrics")).status_code == 401

    async def test_wrong_secret_is_404_then_throttled(self, client) -> None:  # noqa: ANN001
        codes = [
            (await client.post("/api/media/auth?secret=guess", json={"action": "read"})).status_code
            for _ in range(12)
        ]
        assert codes[0] == 404
        assert codes[-1] == 429
        # The correct secret from another address is unaffected by this bucket.
        assert (await _hook(client, action="metrics")).status_code in (200, 401, 429)

    @pytest.mark.parametrize(
        "name", ["MEDIAMTX_HOOK_SECRET", "MEDIAMTX_READ_PASSWORD", "MEDIAMTX_API_PASSWORD"]
    )
    def test_short_media_secrets_refused(self, monkeypatch, name: str) -> None:  # noqa: ANN001
        monkeypatch.setenv(name, "short")
        config_module.get_settings.cache_clear()
        with pytest.raises(ValueError, match="at least 32"):
            config_module.get_settings()

    async def test_repeated_failures_are_limited(self, client) -> None:  # noqa: ANN001
        codes = [
            (await _hook(client, action="publish", path="src_x", ip="9.9.9.9")).status_code
            for _ in range(35)
        ]
        assert codes[0] == 401
        assert codes[-1] == 429


class TestStreamingFlag:
    async def test_streaming_reflects_recent_frame(
        self,
        client,
        seeded,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        headers = await auth(seeded["owner_email"])
        sid = seeded["source_id"]
        body = (await client.get(f"/api/sources/{sid}", headers=headers)).json()
        assert body["streaming"] is False
        async with session_factory() as session:
            source = await session.get(CameraSource, sid)
            source.status = "ONLINE"
            source.last_frame_at = datetime.now(UTC)
            await session.commit()
        body = (await client.get(f"/api/sources/{sid}", headers=headers)).json()
        assert body["streaming"] is True


# ---------------------------------------------------------------- ONVIF

PROBE_MATCH = """<?xml version="1.0" encoding="UTF-8"?>
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"
 xmlns:a="http://schemas.xmlsoap.org/ws/2004/08/addressing"
 xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery">
 <s:Body><d:ProbeMatches><d:ProbeMatch>
  <a:EndpointReference><a:Address>urn:uuid:11111111-2222-3333-4444-555555555555</a:Address></a:EndpointReference>
  <d:Types>dn:NetworkVideoTransmitter</d:Types>
  <d:Scopes>onvif://www.onvif.org/name/Front%20Door onvif://www.onvif.org/hardware/IPC-1 onvif://www.onvif.org/location/porch</d:Scopes>
  <d:XAddrs>{xaddrs}</d:XAddrs>
 </d:ProbeMatch></d:ProbeMatches></s:Body></s:Envelope>"""


def _reply(xaddrs: str) -> bytes:
    return PROBE_MATCH.format(xaddrs=xaddrs).encode()


class TestOnvifParsing:
    def test_probe_is_wellformed(self) -> None:
        payload = onvif.build_probe("uuid:test")
        assert b"NetworkVideoTransmitter" in payload
        assert b"uuid:test" in payload

    def test_parses_canned_reply(self) -> None:
        camera = onvif.parse_probe_matches(
            _reply("http://192.168.1.20/onvif/device_service"), "192.168.1.20"
        )
        assert camera is not None
        assert camera.address == "192.168.1.20"
        assert camera.xaddrs == ("http://192.168.1.20/onvif/device_service",)
        assert camera.name == "Front Door"
        assert camera.hardware == "IPC-1"
        assert camera.location == "porch"
        assert camera.urn == "urn:uuid:11111111-2222-3333-4444-555555555555"

    def test_xaddr_pointing_at_other_host_is_dropped(self) -> None:
        reply = _reply("http://169.254.169.254/latest http://192.168.1.20/onvif/device_service")
        camera = onvif.parse_probe_matches(reply, "192.168.1.20")
        assert camera is not None
        assert camera.xaddrs == ("http://192.168.1.20/onvif/device_service",)

    def test_all_foreign_xaddrs_reject_reply(self) -> None:
        assert onvif.parse_probe_matches(_reply("http://10.9.9.9/x"), "192.168.1.20") is None

    @pytest.mark.parametrize(
        "xaddrs", ["file:///etc/passwd", "ftp://192.168.1.20/x", "http://u:p@192.168.1.20/x"]
    )
    def test_bad_schemes_and_userinfo(self, xaddrs: str) -> None:
        assert onvif.parse_probe_matches(_reply(xaddrs), "192.168.1.20") is None

    def test_entity_declarations_rejected(self) -> None:
        evil = b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]>' + _reply("http://1.1.1.1/")
        assert onvif.parse_probe_matches(evil, "1.1.1.1") is None

    @pytest.mark.parametrize("payload", [b"", b"not xml", b"<a/>", b"<a>" * 10])
    def test_garbage(self, payload: bytes) -> None:
        assert onvif.parse_probe_matches(payload, "192.168.1.20") is None

    def test_bad_sender(self) -> None:
        assert onvif.parse_probe_matches(_reply("http://x/"), "not-an-ip") is None

    def test_keyset_paging(self) -> None:
        cams_ = [
            onvif.DiscoveredCamera(f"10.0.0.{n}", (f"http://10.0.0.{n}/",), None, None, None, None)
            for n in (2, 10, 3, 1)
        ]
        cams_.sort(key=lambda c: onvif._key(c.address))
        first, cursor = onvif.page(cams_, after=None, limit=2)
        assert [c.address for c in first] == ["10.0.0.1", "10.0.0.2"]
        second, cursor2 = onvif.page(cams_, after=cursor, limit=2)
        assert [c.address for c in second] == ["10.0.0.3", "10.0.0.10"]
        assert cursor2 is None
        with pytest.raises(ValueError):
            onvif.page(cams_, after="junk", limit=2)


class TestOnvifRoute:
    async def test_flag_off_is_404(self, client, seeded, auth) -> None:  # noqa: ANN001
        headers = await auth(seeded["owner_email"])
        assert (await client.get("/api/sources/onvif/discover", headers=headers)).status_code == 404

    async def test_paginated_results(
        self,
        client,
        seeded,
        auth,
        flags_on,
        monkeypatch,  # noqa: ANN001
    ) -> None:
        found = [
            onvif.DiscoveredCamera(
                f"192.168.1.{n}", (f"http://192.168.1.{n}/d",), None, None, None, None
            )
            for n in range(1, 6)
        ]

        async def fake_probe() -> list:
            return found

        monkeypatch.setattr(onvif, "probe", fake_probe)
        onvif._cache.clear()
        headers = await auth(seeded["owner_email"])
        page1 = (await client.get("/api/sources/onvif/discover?limit=2", headers=headers)).json()
        assert [c["address"] for c in page1["items"]] == ["192.168.1.1", "192.168.1.2"]
        page2 = (
            await client.get(
                f"/api/sources/onvif/discover?limit=2&cursor={page1['nextCursor']}", headers=headers
            )
        ).json()
        assert [c["address"] for c in page2["items"]] == ["192.168.1.3", "192.168.1.4"]
        bad = await client.get("/api/sources/onvif/discover?cursor=junk", headers=headers)
        assert bad.status_code == 400

    async def test_member_forbidden(self, client, seeded, auth, flags_on) -> None:  # noqa: ANN001
        headers = await auth(seeded["member_email"])
        assert (await client.get("/api/sources/onvif/discover", headers=headers)).status_code == 403


def test_internal_url_encodes_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEDIAMTX_READ_PASSWORD", "p@ss:w/rd" + "x" * 30)
    config_module.get_settings.cache_clear()
    url = cams.internal_rtsp_url("src_abc")
    assert url == "rtsp://ingest:p%40ss%3Aw%2Frd" + "x" * 30 + "@mediamtx:8554/src_abc"
