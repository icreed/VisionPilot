"""Regression tests for the second phase 5 review: egress proxy, webhook isolation, cost prune.

Each test fails if the fix it covers is reverted. SQLite, fakes and stub subprocesses only.
"""

from __future__ import annotations

import json
import stat
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from test_public_api_compliance import (
    Recorder,
    flags_on,  # noqa: F401
    new_endpoint,
)
from visionpilot_core.devices.adapters import HttpRequest, HttpResponse
from visionpilot_core.enums import SourceKind

from app.models import ModelCost, WebhookDelivery
from app.services import costs, webhooks
from app.services.connection_test import FfmpegGrabber

# ------------------------------------------------------------------ connection test egress proxy

_STUB = f"""#!{sys.executable}
import json, os, socket, sys
args = sys.argv[1:]
log = os.environ["STUB_LOG"]
proxy = None
if "-http_proxy" in args:
    proxy = args[args.index("-http_proxy") + 1]
probe = None
if proxy and os.environ.get("STUB_PROBE"):
    host, port = proxy.removeprefix("http://").split(":")
    with socket.create_connection((host, int(port)), timeout=5) as s:
        s.sendall(b"GET http://169.254.169.254/latest/meta-data/ HTTP/1.1\\r\\nHost: 169.254.169.254\\r\\n\\r\\n")
        probe = s.recv(200).split(b"\\r\\n")[0].decode()
with open(log, "a") as f:
    f.write(json.dumps({{"args": args, "env_proxy": os.environ.get("http_proxy"), "probe": probe}}) + "\\n")
if os.path.basename(sys.argv[0]) == "ffprobe":
    print(json.dumps({{"streams": [{{"codec_name": "h264", "width": 640, "height": 480}}]}}))
else:
    sys.stdout.buffer.write(b"\\xff\\xd8jpeg")
"""


def _stub(tmp_path: Path, name: str) -> str:
    path = tmp_path / name
    path.write_text(_STUB)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


def _records(log: Path) -> list[dict]:
    return [json.loads(line) for line in log.read_text().splitlines()]


@pytest.mark.parametrize("kind", [SourceKind.HTTP_MJPEG, SourceKind.HLS])
async def test_http_grab_runs_through_the_egress_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: SourceKind
) -> None:
    log = tmp_path / "calls.jsonl"
    monkeypatch.setenv("STUB_LOG", str(log))
    grabber = FfmpegGrabber(_stub(tmp_path, "ffmpeg"), _stub(tmp_path, "ffprobe"))
    result = await grabber.grab("http://cam.example.com/live", kind, timeout_s=5)
    assert result.codec == "h264"
    calls = _records(log)
    assert len(calls) == 2
    for call in calls:
        args = call["args"]
        proxy = args[args.index("-http_proxy") + 1]
        assert proxy.startswith("http://127.0.0.1:")
        assert call["env_proxy"] == proxy


async def test_rtsp_grab_does_not_use_the_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "calls.jsonl"
    monkeypatch.setenv("STUB_LOG", str(log))
    grabber = FfmpegGrabber(_stub(tmp_path, "ffmpeg"), _stub(tmp_path, "ffprobe"))
    await grabber.grab("rtsp://8.8.8.8:554/s", SourceKind.RTSP_DIRECT, timeout_s=5)
    assert all("-http_proxy" not in c["args"] for c in _records(log))


async def test_proxy_refuses_a_metadata_address_that_ffmpeg_would_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stub standing in for ffmpeg asks the real proxy for 169.254.169.254."""
    log = tmp_path / "calls.jsonl"
    monkeypatch.setenv("STUB_LOG", str(log))
    monkeypatch.setenv("STUB_PROBE", "1")
    grabber = FfmpegGrabber(_stub(tmp_path, "ffmpeg"), _stub(tmp_path, "ffprobe"))
    await grabber.grab("http://cam.example.com/live", SourceKind.HLS, timeout_s=5)
    probes = [c["probe"] for c in _records(log)]
    assert probes and all(p and p.split()[1] in {"403", "502"} for p in probes), probes


def test_pre_flight_is_gone() -> None:
    from app.services import connection_test

    assert not hasattr(connection_test, "vet_http_source")


# ------------------------------------------------------------------ webhook sweep isolation


@pytest.mark.usefixtures("flags_on")
class TestDeadEndpointIsolation:
    async def _setup(self, client, seeded, auth, session_factory, monkeypatch, n: int) -> None:  # noqa: ANN001
        headers = await auth(seeded["owner_email"])
        await new_endpoint(
            client, headers, url="https://dead.example.com/in", monkeypatch=monkeypatch
        )
        for _ in range(n):
            async with session_factory() as session:
                await webhooks.enqueue(session, seeded["org_id"], "event.created", {"e": 1})
                await session.commit()
        await new_endpoint(
            client, headers, url="https://ok.example.com/in", monkeypatch=monkeypatch
        )
        async with session_factory() as session:
            await webhooks.enqueue(session, seeded["org_id"], "event.created", {"e": 2})
            await session.commit()

    async def test_dead_endpoint_cannot_fill_the_batch(
        self, client, seeded, auth, session_factory, monkeypatch
    ) -> None:  # noqa: ANN001
        await self._setup(client, seeded, auth, session_factory, monkeypatch, 12)
        monkeypatch.setattr(webhooks, "BATCH", 6)
        recorder = Recorder()
        seen: list[str] = []

        async def sender(request: HttpRequest, **kwargs) -> HttpResponse:  # noqa: ANN003
            seen.append(request.url)
            if "dead" in request.url:
                raise TimeoutError("receiver down")
            return await recorder(request, **kwargs)

        await webhooks.deliver_due(sender)
        assert "https://ok.example.com/in" in seen, "the healthy endpoint was starved"
        async with session_factory() as session:
            delivered = (
                await session.execute(
                    sa.select(sa.func.count())
                    .select_from(WebhookDelivery)
                    .where(WebhookDelivery.status == "delivered")
                )
            ).scalar_one()
        assert delivered >= 1

    async def test_one_failure_skips_the_rest_of_that_endpoint_in_the_sweep(
        self, client, seeded, auth, session_factory, monkeypatch
    ) -> None:  # noqa: ANN001
        await self._setup(client, seeded, auth, session_factory, monkeypatch, 4)
        dead_calls = 0

        async def sender(request: HttpRequest, **kwargs) -> HttpResponse:  # noqa: ANN003
            nonlocal dead_calls
            if "dead" in request.url:
                dead_calls += 1
                raise TimeoutError("receiver down")
            return HttpResponse(status=200, body=b"")

        await webhooks.deliver_due(sender)
        assert dead_calls == 1
        async with session_factory() as session:
            pending = (
                await session.execute(
                    sa.select(sa.func.count())
                    .select_from(WebhookDelivery)
                    .where(WebhookDelivery.status == "pending")
                )
            ).scalar_one()
        assert pending == 5  # five for the dead endpoint, one of them rescheduled, four untouched


# ------------------------------------------------------------------ cost prune


async def _old_costs(session_factory, org_id: str, n: int) -> None:  # noqa: ANN001
    old = datetime.now(UTC) - timedelta(days=500)
    async with session_factory() as session:
        session.add_all(
            ModelCost(
                org_id=org_id, kind="vlm", binding_id="b", calls=1, cost_micros=1, created_at=old
            )
            for _ in range(n)
        )
        await session.commit()


async def test_prune_continues_past_the_old_iteration_cap(
    session_factory, seeded, monkeypatch: pytest.MonkeyPatch
) -> None:  # noqa: ANN001
    monkeypatch.setattr(costs, "PRUNE_BATCH", 1)
    await _old_costs(session_factory, seeded["org_id"], 130)
    assert await costs.prune_costs() == 130


async def test_prune_stops_when_the_time_budget_is_spent(session_factory, seeded) -> None:  # noqa: ANN001
    await _old_costs(session_factory, seeded["org_id"], 3)
    assert await costs.prune_costs(time_budget_s=0) == 0
    assert await costs.prune_costs() == 3
