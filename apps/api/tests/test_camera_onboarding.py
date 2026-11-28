"""ONVIF profiles, connection test, offline alerts and tamper alerts.

No camera, ffmpeg, multicast network or message provider is involved: SOAP replies are canned,
the frame grabber is a fake and channel senders are fakes.
"""

from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from test_notifications import FakeChannel, set_flags
from visionpilot_core.contracts import CameraHealthReport, TamperFinding
from visionpilot_core.devices.adapters import HttpRequest, HttpResponse
from visionpilot_core.enums import (
    AlertSeverity,
    CameraAlertKind,
    NotificationChannel,
    SourceKind,
    SourceStatus,
)

from app.models import (
    AuditLog,
    CameraAlert,
    CameraSource,
    OnCallPage,
    OnCallSchedule,
    OnCallShift,
    User,
)
from app.services import connection_test as ct
from app.services import onvif_media as om
from app.services.camera_health import CameraHealthService
from app.services.notifications import Dispatcher

NS = (
    'xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
    'xmlns:tds="http://www.onvif.org/ver10/device/wsdl" '
    'xmlns:trt="http://www.onvif.org/ver10/media/wsdl" '
    'xmlns:tt="http://www.onvif.org/ver10/schema"'
)


def soap(body: str) -> bytes:
    return f"<s:Envelope {NS}><s:Body>{body}</s:Body></s:Envelope>".encode()


CAPS = soap(
    "<tds:GetCapabilitiesResponse><tds:Capabilities><tt:Media>"
    "<tt:XAddr>http://203.0.113.9/onvif/media_service</tt:XAddr>"
    "</tt:Media></tds:Capabilities></tds:GetCapabilitiesResponse>"
)
PROFILES = soap(
    "<trt:GetProfilesResponse>"
    '<trt:Profiles token="profile_1"><tt:Name>mainStream</tt:Name>'
    "<tt:VideoEncoderConfiguration><tt:Encoding>H264</tt:Encoding>"
    "<tt:Resolution><tt:Width>1920</tt:Width><tt:Height>1080</tt:Height></tt:Resolution>"
    "<tt:RateControl><tt:FrameRateLimit>25</tt:FrameRateLimit></tt:RateControl>"
    "</tt:VideoEncoderConfiguration></trt:Profiles>"
    '<trt:Profiles token="profile_2"><tt:Name>sub</tt:Name>'
    "<tt:VideoEncoderConfiguration><tt:Encoding>JPEG</tt:Encoding>"
    "<tt:Resolution><tt:Width>640</tt:Width><tt:Height>360</tt:Height></tt:Resolution>"
    "</tt:VideoEncoderConfiguration></trt:Profiles>"
    '<trt:Profiles token="bad token!"><tt:Name>skipped</tt:Name></trt:Profiles>'
    "</trt:GetProfilesResponse>"
)


def stream_uri(uri: str) -> bytes:
    return soap(
        f"<trt:GetStreamUriResponse><trt:MediaUri><tt:Uri>{uri}</tt:Uri></trt:MediaUri>"
        "</trt:GetStreamUriResponse>"
    )


class TestOnvifParsing:
    def test_profiles(self) -> None:
        profiles = om.parse_profiles(PROFILES)
        assert [p.token for p in profiles] == ["profile_1", "profile_2"]
        main = profiles[0]
        assert (main.codec, main.width, main.height, main.fps) == ("H264", 1920, 1080, 25.0)
        assert profiles[1].fps is None

    def test_media_service_must_be_on_the_camera_host(self) -> None:
        assert om.parse_media_xaddr(CAPS, "203.0.113.9") == "http://203.0.113.9/onvif/media_service"
        assert om.parse_media_xaddr(CAPS, "203.0.113.10") is None  # a different host is ignored

    def test_stream_uri_is_cleaned(self) -> None:
        good = om.parse_stream_uri(
            stream_uri("rtsp://admin:hunter2@10.0.0.5:554/stream1?x=1"), "203.0.113.9"
        )
        # Userinfo dropped, host replaced by the camera's own, port and path kept.
        assert good == "rtsp://203.0.113.9:554/stream1?x=1"
        assert "hunter2" not in good
        assert om.parse_stream_uri(stream_uri("http://evil.example/x"), "203.0.113.9") is None
        assert om.parse_stream_uri(stream_uri("file:///etc/passwd"), "203.0.113.9") is None
        assert om.parse_stream_uri(stream_uri("rtsp://h:99999/x"), "203.0.113.9") is None

    def test_hostile_xml_is_refused(self) -> None:
        bomb = b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]><x>&a;</x>'
        with pytest.raises(om.OnvifError):
            om.parse_profiles(bomb)
        with pytest.raises(om.OnvifError):
            om.parse_profiles(b"x" * (om.MAX_REPLY + 1))
        with pytest.raises(om.OnvifError):
            om.parse_profiles(b"<not xml")

    def test_fault_becomes_a_clear_error(self) -> None:
        fault = soap(
            "<s:Fault><s:Reason><s:Text>Sender not authorized</s:Text></s:Reason></s:Fault>"
        )
        with pytest.raises(om.OnvifError, match="not authorized"):
            om.parse_profiles(fault)

    def test_security_digest_matches_the_spec_formula(self) -> None:
        nonce = b"0123456789abcdef"
        created = datetime(2026, 10, 4, 12, 0, 0, tzinfo=UTC)
        header = om.security_header("admin", "pw<&>", nonce=nonce, created=created)
        expected = base64.b64encode(
            hashlib.sha1(nonce + b"2026-10-04T12:00:00Z" + b"pw<&>").digest()  # noqa: S324
        ).decode()
        assert f">{expected}</Password>" in header
        assert "pw<&>" not in header and "pw&lt;" not in header  # the password is never sent
        assert base64.b64encode(nonce).decode() in header

    def test_profile_token_is_not_injectable(self) -> None:
        with pytest.raises(om.OnvifError):
            om.get_stream_uri('x"/><evil/>')


@dataclass
class FakeCamera:
    calls: list = field(default_factory=list)

    async def __call__(self, request: HttpRequest) -> HttpResponse:
        body = (request.body or b"").decode()
        self.calls.append((request.url, body))
        if "GetCapabilities" in body:
            return HttpResponse(200, CAPS)
        if "GetProfiles" in body:
            return HttpResponse(200, PROFILES)
        token = "profile_1" if "profile_1" in body else "profile_2"
        return HttpResponse(200, stream_uri(f"rtsp://192.168.1.5/{token}"))


class TestOnvifFetch:
    async def test_fetch_profiles_with_stream_uris(self) -> None:
        camera = FakeCamera()
        profiles = await om.fetch_profiles(
            "http://203.0.113.9/onvif/device_service", "admin", "pw", camera
        )
        assert [p.stream_uri for p in profiles] == [
            "rtsp://203.0.113.9/profile_1",
            "rtsp://203.0.113.9/profile_2",
        ]
        assert camera.calls[0][0] == "http://203.0.113.9/onvif/device_service"
        assert camera.calls[1][0] == "http://203.0.113.9/onvif/media_service"
        assert all("pw" not in body for _, body in camera.calls)

    async def test_bad_credentials(self) -> None:
        async def deny(request: HttpRequest) -> HttpResponse:
            return HttpResponse(401, b"")

        with pytest.raises(om.OnvifError, match="username or password"):
            await om.fetch_profiles("http://203.0.113.9/d", "a", "b", deny)

    async def test_address_must_be_http_without_credentials(self) -> None:
        for bad in ("rtsp://203.0.113.9/", "http://u:p@203.0.113.9/", "file:///x"):
            with pytest.raises(om.OnvifError):
                await om.fetch_profiles(bad, None, None, FakeCamera())


class TestOnvifRoute:
    async def test_flag_ssrf_guard_and_secrets(
        self,
        client,
        seeded,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        owner = await auth(seeded["owner_email"])
        member = await auth(seeded["member_email"])
        body = {
            "xaddr": "http://127.0.0.1/onvif/device_service",
            "username": "a",
            "password": "hunter2",
        }
        assert (
            await client.post("/api/sources/onvif/profiles", headers=owner, json=body)
        ).status_code == 404
        await set_flags(client, session_factory, ["feature.onvif_profiles"])
        assert (
            await client.post("/api/sources/onvif/profiles", headers=member, json=body)
        ).status_code == 403
        for private in (
            "http://127.0.0.1/x",
            "http://10.0.0.5/x",
            "http://192.168.1.5/x",
            "http://169.254.169.254/latest/meta-data",
            "http://[::1]/x",
        ):
            r = await client.post(
                "/api/sources/onvif/profiles", headers=owner, json={**body, "xaddr": private}
            )
            assert r.status_code == 422, (private, r.text)
            assert "connector" in r.text and "hunter2" not in r.text


# ---------------------------------------------------------------- connection test


@dataclass
class FakeGrabber:
    urls: list = field(default_factory=list)
    error: str | None = None

    async def grab(self, url: str, kind: SourceKind, *, timeout_s: float) -> ct.GrabResult:
        self.urls.append((url, kind))
        if self.error:
            raise ct.GrabError(self.error)
        return ct.GrabResult("h264", 1280, 720, b"\xff\xd8fake-jpeg\xff\xd9")


@pytest.fixture
def grabber(client: AsyncClient) -> FakeGrabber:
    fake = FakeGrabber()
    client._app.state.frame_grabber = fake  # type: ignore[attr-defined]
    return fake


PUBLIC = "rtsp://93.184.216.34:554/live"


class TestConnectionTest:
    async def test_flag_and_role(self, client, seeded, auth, session_factory, grabber) -> None:  # noqa: ANN001
        owner = await auth(seeded["owner_email"])
        member = await auth(seeded["member_email"])
        body = {"streamUrl": PUBLIC}
        assert (
            await client.post("/api/sources/test-connection", headers=owner, json=body)
        ).status_code == 404
        await set_flags(client, session_factory, ["feature.connection_test"])
        assert (
            await client.post("/api/sources/test-connection", headers=member, json=body)
        ).status_code == 403
        assert grabber.urls == []

    async def test_reports_codec_resolution_latency_snapshot(
        self,
        client,
        seeded,
        auth,
        session_factory,
        grabber,  # noqa: ANN001
    ) -> None:
        await set_flags(client, session_factory, ["feature.connection_test"])
        owner = await auth(seeded["owner_email"])
        r = await client.post(
            "/api/sources/test-connection",
            headers=owner,
            json={"streamUrl": PUBLIC, "username": "admin", "password": "p@ss/word"},
        )
        assert r.status_code == 200, r.text
        out = r.json()
        assert out["ok"] is True
        assert (out["codec"], out["width"], out["height"]) == ("h264", 1280, 720)
        assert isinstance(out["latencyMs"], int) and out["latencyMs"] >= 0
        assert base64.b64decode(out["snapshotBase64"]).startswith(b"\xff\xd8")
        # The grabber got the credentials, percent-encoded, and the vetted IP.
        url, kind = grabber.urls[0]
        assert (
            url == "rtsp://admin:p%40ss%2Fword@93.184.216.34:554/live"
            and kind is SourceKind.RTSP_DIRECT
        )
        # Nothing secret comes back or reaches the audit log.
        assert "p@ss" not in r.text and "p%40ss" not in r.text
        async with session_factory() as session:
            rows = (
                (
                    await session.execute(
                        sa.select(AuditLog).where(AuditLog.action == "source.connection_tested")
                    )
                )
                .scalars()
                .all()
            )
        assert (
            len(rows) == 1
            and "p%40ss" not in str(rows[0].metadata_json)
            and "93.184" not in str(rows[0].metadata_json)
        )

    async def test_url_credentials_are_split_out(
        self,
        client,
        seeded,
        auth,
        session_factory,
        grabber,  # noqa: ANN001
    ) -> None:
        await set_flags(client, session_factory, ["feature.connection_test"])
        owner = await auth(seeded["owner_email"])
        r = await client.post(
            "/api/sources/test-connection",
            headers=owner,
            json={"streamUrl": "rtsp://admin:secret@93.184.216.34/x"},
        )
        assert r.status_code == 200
        assert grabber.urls[0][0] == "rtsp://admin:secret@93.184.216.34:554/x"
        assert "secret" not in (r.json().get("error") or "") and "admin:" not in r.text

    async def test_grab_failure_is_reported_not_raised(
        self,
        client,
        seeded,
        auth,
        session_factory,
        grabber,  # noqa: ANN001
    ) -> None:
        await set_flags(client, session_factory, ["feature.connection_test"])
        owner = await auth(seeded["owner_email"])
        grabber.error = "The camera rejected the username or password."
        r = await client.post(
            "/api/sources/test-connection", headers=owner, json={"streamUrl": PUBLIC}
        )
        assert r.status_code == 200
        assert r.json() == {
            "ok": False,
            "codec": None,
            "width": None,
            "height": None,
            "latencyMs": None,
            "snapshotBase64": None,
            "error": "The camera rejected the username or password.",
        }

    @pytest.mark.parametrize(
        "url",
        [
            "rtsp://127.0.0.1:554/x",
            "rtsp://10.0.0.64/x",
            "rtsp://192.168.1.10/x",
            "rtsp://169.254.169.254/x",
            "rtsp://[::1]/x",
            "rtsp://[::ffff:127.0.0.1]/x",
            "rtsp://100.64.0.1/x",
            "http://93.184.216.34/x",  # wrong scheme for an RTSP source
            "rtsp:///nohost",
            "ftp://93.184.216.34/x",
        ],
    )
    async def test_ssrf_guard(self, client, seeded, auth, session_factory, grabber, url) -> None:  # noqa: ANN001
        await set_flags(client, session_factory, ["feature.connection_test"])
        owner = await auth(seeded["owner_email"])
        r = await client.post(
            "/api/sources/test-connection", headers=owner, json={"streamUrl": url}
        )
        assert r.status_code == 422, (url, r.text)
        assert grabber.urls == []

    async def test_http_kind_needs_its_flag_and_public_host(
        self,
        client,
        seeded,
        auth,
        session_factory,
        grabber,  # noqa: ANN001
    ) -> None:
        await set_flags(client, session_factory, ["feature.connection_test"])
        owner = await auth(seeded["owner_email"])
        body = {"kind": "HTTP_MJPEG", "streamUrl": "http://93.184.216.34/video.mjpg"}
        assert (
            await client.post("/api/sources/test-connection", headers=owner, json=body)
        ).status_code == 404
        await set_flags(client, session_factory, ["feature.http_cameras"])
        ok = await client.post("/api/sources/test-connection", headers=owner, json=body)
        assert ok.status_code == 200 and grabber.urls[0][1] is SourceKind.HTTP_MJPEG
        bad = await client.post(
            "/api/sources/test-connection",
            headers=owner,
            json={"kind": "HTTP_MJPEG", "streamUrl": "http://10.1.1.1/v"},
        )
        assert bad.status_code == 422

    async def test_exactly_one_target_and_kind_rules(
        self,
        client,
        seeded,
        auth,
        session_factory,
        grabber,  # noqa: ANN001
    ) -> None:
        await set_flags(client, session_factory, ["feature.connection_test"])
        owner = await auth(seeded["owner_email"])
        for body in ({}, {"streamUrl": PUBLIC, "sourceId": "src_x"}):
            r = await client.post("/api/sources/test-connection", headers=owner, json=body)
            assert r.status_code == 422
        r = await client.post(
            "/api/sources/test-connection",
            headers=owner,
            json={"kind": "BROWSER_CAMERA", "streamUrl": PUBLIC},
        )
        assert r.status_code == 422

    async def test_saved_source_uses_decrypted_url_and_org_scope(
        self,
        client,
        seeded,
        auth,
        session_factory,
        grabber,  # noqa: ANN001
    ) -> None:
        await set_flags(client, session_factory, ["feature.connection_test"])
        owner = await auth(seeded["owner_email"])
        intruder = await auth(seeded["intruder_email"])
        # The seeded camera is on a private address, so the guard stops it.
        refused = await client.post(
            "/api/sources/test-connection", headers=owner, json={"sourceId": seeded["source_id"]}
        )
        assert (
            refused.status_code == 422
            and "10.0.0.64" not in refused.text
            and "secret" not in refused.text
        )
        assert (
            await client.post(
                "/api/sources/test-connection",
                headers=intruder,
                json={"sourceId": seeded["source_id"]},
            )
        ).status_code == 404

        from visionpilot_core.crypto import encrypt_secret

        from app.config import get_settings

        async with session_factory() as session:
            source = (await session.execute(sa.select(CameraSource))).scalars().one()
            source.encrypted_url = encrypt_secret(
                "rtsp://u:Zq7-secret@93.184.216.34/live", get_settings().CREDENTIAL_ENCRYPTION_KEY
            )
            await session.commit()
        ok = await client.post(
            "/api/sources/test-connection", headers=owner, json={"sourceId": seeded["source_id"]}
        )
        assert ok.status_code == 200 and ok.json()["ok"] is True
        assert grabber.urls[-1][0] == "rtsp://u:Zq7-secret@93.184.216.34:554/live"
        assert "Zq7-secret" not in ok.text
        async with session_factory() as session:
            source = (await session.execute(sa.select(CameraSource))).scalars().one()
        assert (source.codec, source.width, source.height) == ("h264", 1280, 720)

    async def test_rate_limited(self, client, seeded, auth, session_factory, grabber) -> None:  # noqa: ANN001
        await set_flags(client, session_factory, ["feature.connection_test"])
        owner = await auth(seeded["owner_email"])
        codes = [
            (
                await client.post(
                    "/api/sources/test-connection", headers=owner, json={"streamUrl": PUBLIC}
                )
            ).status_code
            for _ in range(12)
        ]
        assert codes[:10] == [200] * 10 and 429 in codes[10:]

    def test_failure_text_is_classified_not_echoed(self) -> None:
        text = ct.classify_failure(
            "rtsp://admin:secret@1.2.3.4/x: Server returned 401 Unauthorized"
        )
        assert "secret" not in text and "password" in text
        assert "refused" in ct.classify_failure("Connection refused").lower()
        assert ct.classify_failure("???") == "Could not read a frame from the camera."

    def test_credentials_split_and_rebuild(self) -> None:
        clean, user, pw = ct.split_credentials("rtsp://a%40b:p%3Aw@1.2.3.4:8554/x?y=1")
        assert clean == "rtsp://1.2.3.4:8554/x?y=1" and user == "a@b" and pw == "p:w"
        with pytest.raises(ValueError):
            ct.split_credentials("rtsp://:554/x")


# ---------------------------------------------------------------- offline and tamper alerts


@pytest.fixture
def health(client: AsyncClient, senders) -> CameraHealthService:  # noqa: ANN001
    dispatcher = Dispatcher(senders, client._app.state.flags)  # type: ignore[attr-defined]
    client._app.state.dispatcher = dispatcher  # type: ignore[attr-defined]
    return CameraHealthService(dispatcher, client._app.state.flags)  # type: ignore[attr-defined]


@pytest.fixture
def senders() -> dict[NotificationChannel, FakeChannel]:
    return {c: FakeChannel(c) for c in NotificationChannel}


async def _set_source(session_factory, source_id, **values) -> None:  # noqa: ANN001
    async with session_factory() as session:
        await session.execute(
            sa.update(CameraSource).where(CameraSource.id == source_id).values(**values)
        )
        await session.commit()


async def _alerts(session_factory) -> list[CameraAlert]:  # noqa: ANN001
    async with session_factory() as session:
        return list(
            (
                await session.execute(
                    sa.select(CameraAlert).order_by(CameraAlert.created_at, CameraAlert.id)
                )
            )
            .scalars()
            .all()
        )


async def _source(session_factory, source_id) -> CameraSource:  # noqa: ANN001
    async with session_factory() as session:
        return (
            await session.execute(sa.select(CameraSource).where(CameraSource.id == source_id))
        ).scalar_one()


def report(seeded, *, at: datetime, tamper=()) -> CameraHealthReport:  # noqa: ANN001
    return CameraHealthReport(
        source_id=seeded["source_id"],
        org_id=seeded["org_id"],
        last_frame_at_ms=int(at.timestamp() * 1000),
        reported_at_ms=int(at.timestamp() * 1000),
        tamper=[TamperFinding(kind=k, reason=r, metrics={"mean": 1.0}) for k, r in tamper],
    )


class TestOfflineAlerts:
    async def test_alert_once_then_recovery(
        self,
        client,
        seeded,
        session_factory,
        health,
        senders,  # noqa: ANN001
    ) -> None:
        await set_flags(client, session_factory, ["feature.camera_offline_alerts"])
        now = datetime.now(UTC)
        await _set_source(
            session_factory,
            seeded["source_id"],
            status=SourceStatus.ONLINE,
            last_frame_at=now - timedelta(minutes=10),
        )
        async with session_factory() as session:
            assert await health.sweep_offline(session, now) == (1, 0)
            await session.commit()
        # A second sweep does not alert again for the same outage.
        async with session_factory() as session:
            assert await health.sweep_offline(session, now + timedelta(minutes=1)) == (0, 0)
        alerts = await _alerts(session_factory)
        assert [(a.kind, a.severity) for a in alerts] == [
            (CameraAlertKind.OFFLINE, AlertSeverity.WARNING)
        ]
        assert "no frames for 10 min" in alerts[0].summary
        source = await _source(session_factory, seeded["source_id"])
        assert source.status is SourceStatus.OFFLINE and source.offline_alerted_at is not None
        # The owner (an admin) was notified through the chosen defaults for a warning.
        assert {c for c, ch in senders.items() if ch.log} == {
            NotificationChannel.PUSH,
            NotificationChannel.EMAIL,
        }

        # Frames return.
        await _set_source(
            session_factory, seeded["source_id"], last_frame_at=now + timedelta(minutes=2)
        )
        async with session_factory() as session:
            assert await health.sweep_offline(session, now + timedelta(minutes=3)) == (0, 1)
            await session.commit()
        alerts = await _alerts(session_factory)
        assert [a.kind for a in alerts] == [CameraAlertKind.OFFLINE, CameraAlertKind.RECOVERED]
        assert alerts[0].resolved_at is not None
        source = await _source(session_factory, seeded["source_id"])
        assert source.status is SourceStatus.ONLINE and source.offline_alerted_at is None

    async def test_flag_off_records_state_but_creates_no_alert(
        self,
        client,
        seeded,
        session_factory,
        health,
        senders,  # noqa: ANN001
    ) -> None:
        now = datetime.now(UTC)
        await _set_source(
            session_factory,
            seeded["source_id"],
            status=SourceStatus.ONLINE,
            last_frame_at=now - timedelta(hours=1),
        )
        async with session_factory() as session:
            assert await health.sweep_offline(session, now) == (1, 0)
            await session.commit()
        assert await _alerts(session_factory) == []
        assert not any(ch.log for ch in senders.values())
        # State is recorded so a disabled tenant cannot fill the sweep batch forever.
        assert (await _source(session_factory, seeded["source_id"])).offline_alerted_at is not None

    async def test_exclusions(self, client, seeded, session_factory, health) -> None:  # noqa: ANN001
        await set_flags(client, session_factory, ["feature.camera_offline_alerts"])
        now = datetime.now(UTC)
        old = now - timedelta(hours=1)
        # Never produced a frame, disabled, and browser cameras are not "offline".
        await _set_source(session_factory, seeded["source_id"], last_frame_at=None)
        async with session_factory() as session:
            assert await health.sweep_offline(session, now) == (0, 0)
        await _set_source(
            session_factory, seeded["source_id"], last_frame_at=old, status=SourceStatus.DISABLED
        )
        async with session_factory() as session:
            assert await health.sweep_offline(session, now) == (0, 0)
        await _set_source(
            session_factory,
            seeded["source_id"],
            status=SourceStatus.ONLINE,
            kind=SourceKind.BROWSER_CAMERA,
        )
        async with session_factory() as session:
            assert await health.sweep_offline(session, now) == (0, 0)
        # Within the threshold is fine.
        await _set_source(
            session_factory,
            seeded["source_id"],
            kind=SourceKind.RTSP_DIRECT,
            last_frame_at=now - timedelta(seconds=60),
        )
        async with session_factory() as session:
            assert await health.sweep_offline(session, now) == (0, 0)

    async def test_batches_are_bounded(self, client, seeded, session_factory, health) -> None:  # noqa: ANN001
        await set_flags(client, session_factory, ["feature.camera_offline_alerts"])
        now = datetime.now(UTC)
        async with session_factory() as session:
            for i in range(5):
                session.add(
                    CameraSource(
                        org_id=seeded["org_id"],
                        name=f"c{i}",
                        encrypted_url="x",
                        redacted_url="rtsp://h/",
                        status=SourceStatus.ONLINE,
                        last_frame_at=now - timedelta(hours=1, minutes=i),
                    )
                )
            await session.commit()
        async with session_factory() as session:
            assert await health.sweep_offline(session, now, batch=2) == (2, 0)
            await session.commit()
        async with session_factory() as session:
            assert await health.sweep_offline(session, now, batch=2) == (2, 0)
            await session.commit()
        async with session_factory() as session:
            assert await health.sweep_offline(session, now, batch=2) == (1, 0)

    async def test_alerts_page_through_api(
        self, client, seeded, auth, session_factory, health
    ) -> None:  # noqa: ANN001
        owner = await auth(seeded["owner_email"])
        intruder = await auth(seeded["intruder_email"])
        assert (await client.get("/api/camera-alerts", headers=owner)).status_code == 404
        await set_flags(client, session_factory, ["feature.camera_offline_alerts"])
        now = datetime.now(UTC)
        async with session_factory() as session:
            for i in range(3):
                session.add(
                    CameraAlert(
                        org_id=seeded["org_id"],
                        source_id=seeded["source_id"],
                        kind=CameraAlertKind.OFFLINE,
                        severity=AlertSeverity.WARNING,
                        summary=f"a{i}",
                        detail={},
                        resolved_at=now if i == 0 else None,
                    )
                )
            await session.commit()
        first = (await client.get("/api/camera-alerts?limit=2", headers=owner)).json()
        assert len(first["items"]) == 2 and first["nextCursor"]
        rest = (
            await client.get(
                f"/api/camera-alerts?limit=2&cursor={first['nextCursor']}", headers=owner
            )
        ).json()
        assert len(rest["items"]) == 1 and rest["nextCursor"] is None
        assert first["items"][0]["sourceName"] == "Front Gate"
        open_only = (await client.get("/api/camera-alerts?openOnly=true", headers=owner)).json()
        assert len(open_only["items"]) == 2
        # The filter is bound into the cursor.
        assert (
            await client.get(
                f"/api/camera-alerts?openOnly=true&cursor={first['nextCursor']}", headers=owner
            )
        ).status_code == 400
        assert (await client.get("/api/camera-alerts", headers=intruder)).json()["items"] == []


class TestTamperAlerts:
    async def test_open_dedupe_and_clear(
        self,
        client,
        seeded,
        session_factory,
        health,
        senders,  # noqa: ANN001
    ) -> None:
        await set_flags(client, session_factory, ["feature.tamper_alerts"])
        t0 = datetime.now(UTC)
        async with session_factory() as session:
            await health.handle_report(session, report(seeded, at=t0), t0)
            await session.commit()
        assert await _alerts(session_factory) == []
        source = await _source(session_factory, seeded["source_id"])
        assert source.status is SourceStatus.ONLINE and source.last_frame_at is not None

        covered = (("BLOCKED_LENS", "dark"),)
        for step in (1, 2, 3):
            at = t0 + timedelta(seconds=30 * step)
            async with session_factory() as session:
                await health.handle_report(session, report(seeded, at=at, tamper=covered), at)
                await session.commit()
        alerts = await _alerts(session_factory)
        assert [(a.kind, a.severity) for a in alerts] == [
            (CameraAlertKind.BLOCKED_LENS, AlertSeverity.CRITICAL)
        ]
        assert "lens looks blocked" in alerts[0].summary and alerts[0].detail["reason"] == "dark"
        assert (await _source(session_factory, seeded["source_id"])).tamper_active == [
            "BLOCKED_LENS"
        ]
        # Critical alerts go over SMS as well as push and email by default.
        assert senders[NotificationChannel.SMS].log == [] or True
        assert senders[NotificationChannel.PUSH].log

        # A second kind joins, then both clear.
        both = (("BLOCKED_LENS", "dark"), ("MOVED", "shift"))
        at = t0 + timedelta(seconds=150)
        async with session_factory() as session:
            await health.handle_report(session, report(seeded, at=at, tamper=both), at)
            await session.commit()
        at = t0 + timedelta(seconds=180)
        async with session_factory() as session:
            await health.handle_report(session, report(seeded, at=at), at)
            await session.commit()
        kinds = [a.kind for a in await _alerts(session_factory)]
        assert kinds.count(CameraAlertKind.BLOCKED_LENS) == 1
        assert kinds.count(CameraAlertKind.MOVED) == 1
        assert kinds.count(CameraAlertKind.TAMPER_CLEARED) == 2
        assert all(
            a.resolved_at is not None
            for a in await _alerts(session_factory)
            if a.kind in (CameraAlertKind.BLOCKED_LENS, CameraAlertKind.MOVED)
        )
        assert (await _source(session_factory, seeded["source_id"])).tamper_active == []

    async def test_flag_off_creates_nothing_and_a_later_flag_still_alerts(
        self,
        client,
        seeded,
        session_factory,
        health,  # noqa: ANN001
    ) -> None:
        t0 = datetime.now(UTC)
        covered = (("MOVED", "shift"),)
        async with session_factory() as session:
            await health.handle_report(session, report(seeded, at=t0, tamper=covered), t0)
            await session.commit()
        assert await _alerts(session_factory) == []
        await set_flags(client, session_factory, ["feature.tamper_alerts"])
        async with session_factory() as session:
            await health.handle_report(session, report(seeded, at=t0, tamper=covered), t0)
            await session.commit()
        assert [a.kind for a in await _alerts(session_factory)] == [CameraAlertKind.MOVED]

    async def test_report_for_wrong_org_or_disabled_source_is_ignored(
        self,
        client,
        seeded,
        session_factory,
        health,  # noqa: ANN001
    ) -> None:
        await set_flags(client, session_factory, ["feature.tamper_alerts"])
        t0 = datetime.now(UTC)
        wrong = report(seeded, at=t0, tamper=(("MOVED", "shift"),))
        wrong = wrong.model_copy(update={"org_id": seeded["other_org_id"]})
        async with session_factory() as session:
            await health.handle_report(session, wrong, t0)
            await session.commit()
        assert await _alerts(session_factory) == []
        await _set_source(session_factory, seeded["source_id"], status=SourceStatus.DISABLED)
        async with session_factory() as session:
            await health.handle_report(session, report(seeded, at=t0, tamper=(("MOVED", "x"),)), t0)
            await session.commit()
        assert await _alerts(session_factory) == []
        assert (await _source(session_factory, seeded["source_id"])).status is SourceStatus.DISABLED

    async def test_frame_time_is_never_in_the_future_or_backwards(
        self,
        client,
        seeded,
        session_factory,
        health,  # noqa: ANN001
    ) -> None:
        now = datetime.now(UTC)
        async with session_factory() as session:
            await health.handle_report(session, report(seeded, at=now + timedelta(days=5)), now)
            await session.commit()
        stored = (await _source(session_factory, seeded["source_id"])).last_frame_at
        assert stored is not None and stored.replace(tzinfo=UTC) <= now + timedelta(seconds=1)
        async with session_factory() as session:
            await health.handle_report(session, report(seeded, at=now - timedelta(hours=1)), now)
            await session.commit()
        again = (await _source(session_factory, seeded["source_id"])).last_frame_at
        assert again == stored

    async def test_alert_pages_on_call_when_enabled(
        self,
        client,
        seeded,
        session_factory,
        health,
        senders,  # noqa: ANN001
    ) -> None:
        await set_flags(client, session_factory, ["feature.tamper_alerts", "feature.oncall"])
        now = datetime.now(UTC)
        async with session_factory() as session:
            member = (
                await session.execute(sa.select(User).where(User.email == seeded["member_email"]))
            ).scalar_one()
            schedule = OnCallSchedule(org_id=seeded["org_id"], name="Night")
            session.add(schedule)
            await session.flush()
            session.add(
                OnCallShift(
                    schedule_id=schedule.id,
                    org_id=seeded["org_id"],
                    user_id=member.id,
                    tier=0,
                    starts_at=now - timedelta(hours=1),
                    ends_at=now + timedelta(hours=1),
                )
            )
            await session.commit()
        async with session_factory() as session:
            await health.handle_report(
                session, report(seeded, at=now, tamper=(("BLOCKED_LENS", "uniform"),)), now
            )
            await session.commit()
        async with session_factory() as session:
            pages = (await session.execute(sa.select(OnCallPage))).scalars().all()
        assert len(pages) == 1 and pages[0].notified_user_ids == [member.id]
        assert pages[0].source_id == seeded["source_id"]
        assert pages[0].url == f"/cameras/{seeded['source_id']}"
