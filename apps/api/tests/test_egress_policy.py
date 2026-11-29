"""Egress policy: config check, startup canary, connection test routing, deploy manifests."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import yaml
from visionpilot_core.enums import SourceKind

from app import config as config_module
from app.services import connection_test as ct
from app.services.egress_policy import (
    EgressPolicyError,
    validate_proxy_url,
    verify_no_direct_egress,
)

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
def _fresh_settings():  # noqa: ANN201
    config_module.get_settings.cache_clear()
    yield
    config_module.get_settings.cache_clear()


class TestConfigCheck:
    def test_enforced_policy_needs_a_proxy_url(self, monkeypatch) -> None:  # noqa: ANN001
        monkeypatch.setenv("EGRESS_POLICY_ENFORCED", "true")
        monkeypatch.delenv("EGRESS_PROXY_URL", raising=False)
        with pytest.raises(ValueError, match="EGRESS_PROXY_URL"):
            config_module.Settings()  # type: ignore[call-arg]

    def test_enforced_policy_with_proxy_loads(self, monkeypatch) -> None:  # noqa: ANN001
        monkeypatch.setenv("EGRESS_POLICY_ENFORCED", "true")
        monkeypatch.setenv("EGRESS_PROXY_URL", "http://visionpilot-egress-proxy:3128")
        assert config_module.Settings().EGRESS_POLICY_ENFORCED is True  # type: ignore[call-arg]

    def test_policy_off_needs_nothing(self) -> None:
        settings = config_module.Settings()  # type: ignore[call-arg]
        assert settings.EGRESS_POLICY_ENFORCED is False

    @pytest.mark.parametrize(
        "url",
        [
            "",
            "https://proxy:3128",
            "http://proxy",
            "http://user:pw@proxy:3128",
            "http://proxy:3128/path",
            "http://127.0.0.1:3128",
            "http://localhost:3128",
            "http://proxy:notaport",
        ],
    )
    def test_bad_proxy_urls_are_refused(self, url: str) -> None:
        with pytest.raises(EgressPolicyError):
            validate_proxy_url(url)

    def test_good_proxy_url(self) -> None:
        assert validate_proxy_url("http://egress-proxy:3128/") == "http://egress-proxy:3128"


class _Writer:
    closed = False

    def close(self) -> None:
        self.closed = True


class TestStartupCanary:
    async def test_blocked_canary_passes(self) -> None:
        async def blocked(host: str, port: int):  # noqa: ANN202
            raise ConnectionRefusedError

        await verify_no_direct_egress("1.1.1.1:443", connector=blocked)

    async def test_timeout_counts_as_blocked(self) -> None:
        async def hang(host: str, port: int):  # noqa: ANN202
            await asyncio.sleep(5)

        await verify_no_direct_egress("1.1.1.1:443", connector=hang, timeout_s=0.05)

    async def test_reachable_canary_refuses_startup(self) -> None:
        writer = _Writer()

        async def open_(host: str, port: int):  # noqa: ANN202
            return object(), writer

        with pytest.raises(EgressPolicyError, match="connect directly"):
            await verify_no_direct_egress("1.1.1.1:443", connector=open_)
        assert writer.closed

    async def test_bad_canary_value(self) -> None:
        with pytest.raises(EgressPolicyError):
            await verify_no_direct_egress("nonsense")


class TestConnectionTestRouting:
    async def test_enforced_uses_shared_proxy_for_http_kinds(self, monkeypatch) -> None:  # noqa: ANN001
        monkeypatch.setenv("EGRESS_POLICY_ENFORCED", "true")
        monkeypatch.setenv("EGRESS_PROXY_URL", "http://egress-proxy:3128")
        seen: list[str | None] = []

        async def fake_grab(self, url, kind, timeout_s, proxy_url):  # noqa: ANN001, ANN202
            seen.append(proxy_url)
            return ct.GrabResult(None, None, None, b"x")

        monkeypatch.setattr(ct.FfmpegGrabber, "_grab", fake_grab)
        await ct.FfmpegGrabber().grab("http://cam.example/s", SourceKind.HTTP_MJPEG, timeout_s=1)
        assert seen == ["http://egress-proxy:3128"]

    async def test_enforced_refuses_direct_rtsp(self, monkeypatch) -> None:  # noqa: ANN001
        monkeypatch.setenv("EGRESS_POLICY_ENFORCED", "true")
        monkeypatch.setenv("EGRESS_PROXY_URL", "http://egress-proxy:3128")

        async def boom(self, *a, **k):  # noqa: ANN001, ANN002, ANN003, ANN202
            raise AssertionError("must not run ffmpeg directly")

        monkeypatch.setattr(ct.FfmpegGrabber, "_grab", boom)
        with pytest.raises(ct.GrabError, match="connector"):
            await ct.FfmpegGrabber().grab("rtsp://10.0.0.1/s", SourceKind.RTSP_DIRECT, timeout_s=1)


class TestManifests:
    def test_k8s_policy_limits_api_egress_to_the_proxy(self) -> None:
        docs = list(yaml.safe_load_all((ROOT / "deploy/k8s/egress-policy.yaml").read_text()))
        policies = {d["metadata"]["name"]: d for d in docs if d["kind"] == "NetworkPolicy"}
        api = policies["visionpilot-api-egress"]
        assert api["spec"]["policyTypes"] == ["Egress"]
        peers = [peer for rule in api["spec"]["egress"] for peer in rule.get("to", [])]
        # No rule opens the whole internet to the API.
        assert all(p.get("ipBlock", {}).get("cidr") != "0.0.0.0/0" for p in peers)
        assert any(
            p.get("podSelector", {}).get("matchLabels") == {"app": "visionpilot-egress-proxy"}
            for p in peers
        )
        proxy = policies["visionpilot-egress-proxy"]
        blocked = [
            peer["ipBlock"]["except"]
            for rule in proxy["spec"]["egress"]
            for peer in rule.get("to", [])
            if "ipBlock" in peer
        ][0]
        assert "169.254.0.0/16" in blocked and "10.0.0.0/8" in blocked
        assert {d["kind"] for d in docs} >= {"Deployment", "Service", "NetworkPolicy"}

    def test_compose_override_keeps_api_off_the_outbound_network(self) -> None:
        compose = yaml.safe_load((ROOT / "docker-compose.egress.yml").read_text())
        assert compose["networks"]["internal"]["internal"] is True
        assert compose["services"]["api"]["networks"] == ["internal"]
        assert "outbound" in compose["services"]["egress-proxy"]["networks"]
        assert compose["services"]["api"]["environment"]["EGRESS_POLICY_ENFORCED"] == "true"


class TestSweepTracing:
    async def test_traced_wraps_a_sweep_in_a_span_and_is_a_noop_when_off(self) -> None:
        import contextlib

        from visionpilot_core import telemetry

        from app.services.sweeps import traced

        names: list[str] = []

        class Tracer:
            @contextlib.contextmanager
            def start_as_current_span(self, name: str, **kwargs):  # noqa: ANN003, ANN202
                names.append(name)
                yield None

        calls: list[int] = []

        async def reap_expired_media() -> None:
            calls.append(1)

        wrapped = traced(reap_expired_media)
        await wrapped()
        assert calls == [1] and names == []
        telemetry.install_tracing_for_tests(Tracer(), None)
        try:
            await wrapped()
        finally:
            telemetry.reset_tracing_for_tests()
        assert calls == [1, 1] and names == ["sweep.reap_expired_media"]
        assert wrapped.__name__ == "reap_expired_media"
