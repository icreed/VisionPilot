"""Metrics and tracing shared by the API and the workers.

Metrics use a small in-process registry that renders the Prometheus text exposition format
(version 0.0.4), so there is no hard dependency on ``prometheus_client``. Labels must be bounded
sets (route templates, action types, statuses): never put an id or a user supplied string in one.

Tracing is OpenTelemetry and optional. :func:`init_tracing` does nothing unless
``OTEL_EXPORTER_OTLP_ENDPOINT`` is set and the ``opentelemetry-sdk`` and OTLP exporter packages are
installed (extra ``tracing``). :func:`span` is always safe to call: without a configured tracer
it is a no-op context manager. The event id goes on spans as the ``vp.event_id`` attribute.
"""

from __future__ import annotations

import contextlib
import logging
import os
import threading
from collections.abc import Iterator, Mapping, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

log = logging.getLogger(__name__)

DEFAULT_BUCKETS: tuple[float, ...] = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
)

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _fmt_labels(names: Sequence[str], values: Sequence[str], extra: str = "") -> str:
    parts = [f'{n}="{_escape(v)}"' for n, v in zip(names, values, strict=True)]
    if extra:
        parts.append(extra)
    return "{" + ",".join(parts) + "}" if parts else ""


def _num(value: float) -> str:
    if value == float("inf"):
        return "+Inf"
    return repr(float(value)) if value != int(value) else str(int(value))


class _Metric:
    kind = "untyped"

    def __init__(self, name: str, doc: str, labels: Sequence[str]) -> None:
        self.name = name
        self.doc = doc
        self.label_names = tuple(labels)
        self._lock = threading.Lock()

    def _key(self, labels: dict[str, str]) -> tuple[str, ...]:
        if set(labels) != set(self.label_names):
            raise ValueError(f"{self.name} expects labels {self.label_names}")
        return tuple(str(labels[n]) for n in self.label_names)

    def header(self) -> list[str]:
        return [f"# HELP {self.name} {self.doc}", f"# TYPE {self.name} {self.kind}"]

    def render(self) -> list[str]:  # pragma: no cover - abstract
        raise NotImplementedError


class Counter(_Metric):
    kind = "counter"

    def __init__(self, name: str, doc: str, labels: Sequence[str] = ()) -> None:
        super().__init__(name, doc, labels)
        self._values: dict[tuple[str, ...], float] = {}

    def inc(self, amount: float = 1.0, **labels: str) -> None:
        key = self._key(labels)
        with self._lock:
            self._values[key] = self._values.get(key, 0.0) + amount

    def value(self, **labels: str) -> float:
        return self._values.get(self._key(labels), 0.0)

    def render(self) -> list[str]:
        with self._lock:
            items = sorted(self._values.items())
        return [f"{self.name}{_fmt_labels(self.label_names, k)} {_num(v)}" for k, v in items]


class Gauge(_Metric):
    kind = "gauge"

    def __init__(self, name: str, doc: str, labels: Sequence[str] = ()) -> None:
        super().__init__(name, doc, labels)
        self._values: dict[tuple[str, ...], float] = {}

    def set(self, value: float, **labels: str) -> None:
        key = self._key(labels)
        with self._lock:
            self._values[key] = float(value)

    def value(self, **labels: str) -> float:
        return self._values.get(self._key(labels), 0.0)

    def render(self) -> list[str]:
        with self._lock:
            items = sorted(self._values.items())
        return [f"{self.name}{_fmt_labels(self.label_names, k)} {_num(v)}" for k, v in items]


class Histogram(_Metric):
    kind = "histogram"

    def __init__(
        self,
        name: str,
        doc: str,
        labels: Sequence[str] = (),
        buckets: Sequence[float] = DEFAULT_BUCKETS,
    ) -> None:
        super().__init__(name, doc, labels)
        self.buckets = tuple(sorted(buckets))
        # key -> ([cumulative bucket counts], sum, count)
        self._series: dict[tuple[str, ...], tuple[list[int], float, int]] = {}

    def observe(self, value: float, **labels: str) -> None:
        key = self._key(labels)
        with self._lock:
            counts, total, n = self._series.get(key, ([0] * len(self.buckets), 0.0, 0))
            for i, bound in enumerate(self.buckets):
                if value <= bound:
                    counts[i] += 1
            self._series[key] = (counts, total + value, n + 1)

    def count(self, **labels: str) -> int:
        series = self._series.get(self._key(labels))
        return series[2] if series else 0

    def render(self) -> list[str]:
        with self._lock:
            items = sorted((k, (list(c), s, n)) for k, (c, s, n) in self._series.items())
        out: list[str] = []
        for key, (counts, total, n) in items:
            for bound, c in zip(self.buckets, counts, strict=True):
                labels = _fmt_labels(self.label_names, key, f'le="{_num(bound)}"')
                out.append(f"{self.name}_bucket{labels} {c}")
            inf = _fmt_labels(self.label_names, key, 'le="+Inf"')
            out.append(f"{self.name}_bucket{inf} {n}")
            plain = _fmt_labels(self.label_names, key)
            out.append(f"{self.name}_sum{plain} {_num(total)}")
            out.append(f"{self.name}_count{plain} {n}")
        return out


class Registry:
    def __init__(self) -> None:
        self._metrics: dict[str, _Metric] = {}

    def _add(self, metric: _Metric) -> Any:
        existing = self._metrics.get(metric.name)
        if existing is not None:
            return existing
        self._metrics[metric.name] = metric
        return metric

    def counter(self, name: str, doc: str, labels: Sequence[str] = ()) -> Counter:
        result: Counter = self._add(Counter(name, doc, labels))
        return result

    def gauge(self, name: str, doc: str, labels: Sequence[str] = ()) -> Gauge:
        result: Gauge = self._add(Gauge(name, doc, labels))
        return result

    def histogram(
        self,
        name: str,
        doc: str,
        labels: Sequence[str] = (),
        buckets: Sequence[float] = DEFAULT_BUCKETS,
    ) -> Histogram:
        result: Histogram = self._add(Histogram(name, doc, labels, buckets))
        return result

    def render(self) -> str:
        lines: list[str] = []
        for name in sorted(self._metrics):
            metric = self._metrics[name]
            body = metric.render()
            if body:
                lines.extend(metric.header())
                lines.extend(body)
        return "\n".join(lines) + "\n" if lines else ""


REGISTRY = Registry()

HTTP_REQUESTS = REGISTRY.counter(
    "vp_http_requests_total",
    "HTTP requests by method, route template and status",
    ["method", "route", "status"],
)
HTTP_LATENCY = REGISTRY.histogram(
    "vp_http_request_duration_seconds", "HTTP request latency in seconds", ["method", "route"]
)
QUEUE_DEPTH = REGISTRY.gauge(
    "vp_queue_depth", "Entries in a Redis stream (pipeline backlog)", ["stream"]
)
VLM_LATENCY = REGISTRY.histogram(
    "vp_vlm_latency_seconds",
    "Vision-language model call latency in seconds",
    buckets=(0.1, 0.25, 0.5, 1.0, 2.0, 4.0, 8.0, 16.0, 32.0),
)
VLM_CALLS = REGISTRY.counter("vp_vlm_calls_total", "VLM calls by outcome", ["outcome"])
ACTION_OUTCOMES = REGISTRY.counter(
    "vp_action_outcomes_total",
    "Action delivery results by action type and status",
    ["action", "status"],
)
MQTT_CONNECTED = REGISTRY.gauge(
    "vp_mqtt_connected", "1 while the platform MQTT bridge is connected, else 0"
)


def render_metrics() -> str:
    return REGISTRY.render()


# ---------------------------------------------------------------- standalone exposition


def serve_metrics(port: int, host: str = "127.0.0.1") -> ThreadingHTTPServer | None:
    """Serve ``GET /metrics`` from a daemon thread for worker processes with no HTTP server.

    Binds loopback by default. Expose it deliberately (pod network, ``host="0.0.0.0"``) and
    restrict it with a NetworkPolicy or a sidecar, because this endpoint has no authentication.
    """

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - stdlib name
            if self.path.split("?")[0] != "/metrics":
                self.send_error(404)
                return
            body = render_metrics().encode()
            self.send_response(200)
            self.send_header("Content-Type", CONTENT_TYPE)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    try:
        server = ThreadingHTTPServer((host, port), Handler)
    except OSError as exc:
        log.error("metrics server could not bind %s:%d: %s", host, port, exc)
        return None
    threading.Thread(target=server.serve_forever, name="metrics", daemon=True).start()
    return server


def serve_metrics_from_env() -> ThreadingHTTPServer | None:
    """Start the worker metrics server when ``METRICS_PORT`` is set; otherwise do nothing."""
    raw = os.getenv("METRICS_PORT", "").strip()
    if not raw:
        return None
    try:
        port = int(raw)
    except ValueError:
        log.error("METRICS_PORT %r is not a port number", raw)
        return None
    return serve_metrics(port, os.getenv("METRICS_HOST", "127.0.0.1"))


# ---------------------------------------------------------------- tracing

_tracer: Any = None


def init_tracing(service_name: str) -> bool:
    """Configure the OTLP exporter. Returns True only when tracing is active."""
    global _tracer
    endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
    if not endpoint:
        return False
    try:
        from opentelemetry import trace
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError:
        log.warning(
            "OTEL_EXPORTER_OTLP_ENDPOINT is set but the tracing extra is not installed; "
            "tracing stays off"
        )
        return False
    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    _tracer = trace.get_tracer("visionpilot")
    log.info("tracing enabled for %s", service_name)
    return True


def tracing_enabled() -> bool:
    return _tracer is not None


#: Field that carries the W3C trace context next to ``data`` in a Redis stream message.
TRACE_FIELD = "traceparent"
_propagator: Any = None


def _otel_propagator() -> Any:
    from opentelemetry import propagate

    return propagate


def inject_trace_context() -> str | None:
    """Serialised trace context of the current span, or None when tracing is off or no span."""
    if _tracer is None:
        return None
    try:
        propagator = _propagator or _otel_propagator()
        carrier: dict[str, str] = {}
        propagator.inject(carrier)
        return carrier.get("traceparent") or None
    except Exception as exc:  # noqa: BLE001 - tracing must never break a publish
        log.debug("trace inject failed: %s", exc)
        return None


def extract_trace_context(fields: Mapping[str, Any] | None) -> Any:
    """Parent context from a stream message's fields. None when absent, malformed or off."""
    if _tracer is None or not fields:
        return None
    header = fields.get(TRACE_FIELD)
    if not isinstance(header, str) or not header or len(header) > 256:
        return None
    try:
        propagator = _propagator or _otel_propagator()
        return propagator.extract({"traceparent": header})
    except Exception as exc:  # noqa: BLE001
        log.debug("trace extract failed: %s", exc)
        return None


@contextlib.contextmanager
def span(
    name: str,
    *,
    event_id: str | None = None,
    parent: Any = None,
    **attributes: str | int | float | bool,
) -> Iterator[Any]:
    """Run a block inside a span, or just run it when tracing is not configured.

    ``parent`` is a context from :func:`extract_trace_context`; without it the span is a
    child of whatever is current.
    """
    if _tracer is None:
        yield None
        return
    kwargs = {"context": parent} if parent is not None else {}
    with _tracer.start_as_current_span(name, **kwargs) as current:
        if event_id:
            current.set_attribute("vp.event_id", event_id)
        for key, value in attributes.items():
            current.set_attribute(f"vp.{key}", value)
        yield current


def install_tracing_for_tests(tracer: Any, propagator: Any) -> None:
    """Swap in a fake tracer and propagator. Tests only."""
    global _tracer, _propagator
    _tracer = tracer
    _propagator = propagator


def reset_tracing_for_tests() -> None:
    global _tracer, _propagator
    _tracer = None
    _propagator = None
