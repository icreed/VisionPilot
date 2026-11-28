"""Metrics exposition, the /metrics gate, and tracing as a no-op."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from visionpilot_core import telemetry

from app import config as config_module
from app.services.flags import ensure_defaults


@pytest.fixture(autouse=True)
def _fresh_settings():  # noqa: ANN201
    config_module.get_settings.cache_clear()
    yield
    config_module.get_settings.cache_clear()


async def _metrics_flag(client: AsyncClient, session_factory, on: bool) -> None:  # noqa: ANN001
    async with session_factory() as session:
        await ensure_defaults(session)
        await session.execute(
            sa.text("UPDATE feature_flags SET enabled = :v WHERE key = 'feature.metrics'"),
            {"v": 1 if on else 0},
        )
        await session.commit()
    client._app.state.flags.invalidate()  # type: ignore[attr-defined]


class TestExposition:
    def test_counter_gauge_and_histogram_render_prometheus_text(self) -> None:
        reg = telemetry.Registry()
        c = reg.counter("t_total", "things", ["kind"])
        g = reg.gauge("t_depth", "depth")
        h = reg.histogram("t_seconds", "latency", ["route"], buckets=(0.1, 1.0))
        c.inc(kind="a")
        c.inc(2, kind="a")
        g.set(7)
        h.observe(0.05, route="/x")
        h.observe(0.5, route="/x")
        text = reg.render()
        assert "# TYPE t_total counter" in text
        assert 't_total{kind="a"} 3' in text
        assert "t_depth 7" in text
        assert 't_seconds_bucket{route="/x",le="0.1"} 1' in text
        assert 't_seconds_bucket{route="/x",le="1"} 2' in text or 'le="1.0"} 2' in text
        assert 't_seconds_bucket{route="/x",le="+Inf"} 2' in text
        assert 't_seconds_count{route="/x"} 2' in text

    def test_label_values_are_escaped_and_names_are_checked(self) -> None:
        reg = telemetry.Registry()
        c = reg.counter("e_total", "x", ["v"])
        c.inc(v='a"b\\c\nd')
        assert 'v="a\\"b\\\\c\\nd"' in reg.render()
        with pytest.raises(ValueError):
            c.inc(wrong="x")


class TestEndpoint:
    async def test_404_while_the_flag_is_off(self, client: AsyncClient, session_factory) -> None:  # noqa: ANN001
        await _metrics_flag(client, session_factory, False)
        assert (await client.get("/metrics")).status_code == 404

    async def test_403_when_flag_on_but_nothing_configured(
        self,
        client: AsyncClient,
        session_factory,  # noqa: ANN001
    ) -> None:
        await _metrics_flag(client, session_factory, True)
        assert (await client.get("/metrics")).status_code == 403

    async def test_bearer_token_allows_and_wrong_token_denies(
        self,
        client: AsyncClient,
        session_factory,
        monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
    ) -> None:
        monkeypatch.setenv("METRICS_TOKEN", "scrape-token-for-tests")
        config_module.get_settings.cache_clear()
        await _metrics_flag(client, session_factory, True)
        bad = await client.get("/metrics", headers={"Authorization": "Bearer nope"})
        assert bad.status_code == 403
        await client.get("/api/health")
        ok = await client.get(
            "/metrics", headers={"Authorization": "Bearer scrape-token-for-tests"}
        )
        assert ok.status_code == 200
        assert ok.headers["content-type"].startswith("text/plain")
        assert 'vp_http_requests_total{method="GET",route="/api/health",status="200"}' in ok.text
        assert "vp_http_request_duration_seconds_bucket" in ok.text
        assert "vp_mqtt_connected 0" in ok.text

    async def test_allowed_network_works_without_a_token(
        self,
        client: AsyncClient,
        session_factory,
        monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
    ) -> None:
        await _metrics_flag(client, session_factory, True)
        monkeypatch.setenv("METRICS_ALLOWED_NETWORKS", '["10.0.0.0/8"]')
        config_module.get_settings.cache_clear()
        assert (await client.get("/metrics")).status_code == 403
        monkeypatch.setenv("METRICS_ALLOWED_NETWORKS", '["127.0.0.0/8"]')
        config_module.get_settings.cache_clear()
        assert (await client.get("/metrics")).status_code == 200

    async def test_unmatched_paths_do_not_create_series(
        self,
        client: AsyncClient,
        session_factory,
        monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
    ) -> None:
        monkeypatch.setenv("METRICS_TOKEN", "scrape-token-for-tests")
        config_module.get_settings.cache_clear()
        await _metrics_flag(client, session_factory, True)
        await client.get("/api/definitely/not/a/route/12345")
        text = (
            await client.get("/metrics", headers={"Authorization": "Bearer scrape-token-for-tests"})
        ).text
        assert "12345" not in text
        assert 'route="unmatched"' in text

    async def test_metrics_flag_is_registered_and_off_by_default(self) -> None:
        from app.services.flags import DEFAULT_FLAGS

        flags = {f.key: f for f in DEFAULT_FLAGS}
        assert flags["feature.metrics"].enabled is False
        assert flags["feature.tracing"].enabled is False


class TestTracing:
    def test_span_is_a_no_op_when_not_configured(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
        telemetry.reset_tracing_for_tests()
        assert telemetry.init_tracing("test") is False
        assert telemetry.tracing_enabled() is False
        with telemetry.span("x", event_id="evt_1", frames=3) as current:
            assert current is None

    def test_missing_sdk_leaves_tracing_off(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector:4318")
        telemetry.reset_tracing_for_tests()
        try:
            import opentelemetry.sdk  # noqa: F401
        except ImportError:
            assert telemetry.init_tracing("test") is False
        telemetry.reset_tracing_for_tests()

    def test_span_sets_the_event_id_attribute_when_a_tracer_exists(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: dict[str, object] = {}

        class FakeSpan:
            def set_attribute(self, key: str, value: object) -> None:
                seen[key] = value

        class FakeCtx:
            def __enter__(self) -> FakeSpan:
                return FakeSpan()

            def __exit__(self, *exc: object) -> None:
                return None

        class FakeTracer:
            def start_as_current_span(self, name: str) -> FakeCtx:
                seen["name"] = name
                return FakeCtx()

        monkeypatch.setattr(telemetry, "_tracer", FakeTracer())
        with telemetry.span("event.deliver", event_id="evt_9"):
            pass
        telemetry.reset_tracing_for_tests()
        assert seen == {"name": "event.deliver", "vp.event_id": "evt_9"}
