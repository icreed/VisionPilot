"""Trace context across Redis stream messages, with a fake tracer. No OpenTelemetry needed."""

from __future__ import annotations

import contextlib
from typing import Any

import pytest
from pydantic import BaseModel

from visionpilot_core import telemetry
from visionpilot_core.bus import Bus


class FakeSpan:
    def __init__(self, name: str, parent: str | None) -> None:
        self.name = name
        self.parent = parent
        self.trace_id = parent or f"trace{name}"
        self.attributes: dict[str, Any] = {}

    def set_attribute(self, key: str, value: Any) -> None:
        self.attributes[key] = value


class FakeTracer:
    def __init__(self) -> None:
        self.spans: list[FakeSpan] = []
        self.current: FakeSpan | None = None

    @contextlib.contextmanager
    def start_as_current_span(self, name: str, context: Any = None):  # noqa: ANN201
        parent = context["trace"] if context else (self.current.trace_id if self.current else None)
        fake = FakeSpan(name, parent)
        self.spans.append(fake)
        previous, self.current = self.current, fake
        try:
            yield fake
        finally:
            self.current = previous


class FakePropagator:
    def __init__(self, tracer: FakeTracer) -> None:
        self.tracer = tracer

    def inject(self, carrier: dict[str, str]) -> None:
        if self.tracer.current:
            carrier["traceparent"] = f"00-{self.tracer.current.trace_id}-01"

    def extract(self, carrier: dict[str, str]) -> dict[str, str]:
        return {"trace": carrier["traceparent"].split("-")[1]}


class FakeRedis:
    def __init__(self) -> None:
        self.messages: list[tuple[str, dict[str, str]]] = []

    async def xadd(self, stream: str, fields: dict[str, str]) -> str:
        self.messages.append((stream, dict(fields)))
        return "1-0"


class Payload(BaseModel):
    n: int


def make_bus() -> tuple[Bus, FakeRedis]:
    bus = Bus.__new__(Bus)
    fake = FakeRedis()
    bus.client = fake  # type: ignore[assignment]
    return bus, fake


@pytest.fixture
def tracer():  # noqa: ANN201
    fake = FakeTracer()
    telemetry.install_tracing_for_tests(fake, FakePropagator(fake))
    yield fake
    telemetry.reset_tracing_for_tests()


class TestPropagation:
    async def test_context_is_injected_and_consumer_span_joins_the_trace(self, tracer) -> None:  # noqa: ANN001
        bus, redis = make_bus()
        with telemetry.span("producer"):
            await bus.publish("vp:test", Payload(n=1))
        _, fields = redis.messages[0]
        assert fields["traceparent"] == "00-traceproducer-01"
        # The contract payload is untouched and still decodes with the extra field present.
        assert Bus.decode(Payload, fields).n == 1

        with telemetry.span("consume", parent=telemetry.extract_trace_context(fields)):
            pass
        consumer = next(s for s in tracer.spans if s.name == "consume")
        assert consumer.parent == "traceproducer"

    async def test_absent_or_malformed_context_is_tolerated(self, tracer) -> None:  # noqa: ANN001
        assert telemetry.extract_trace_context({"data": "{}"}) is None
        assert telemetry.extract_trace_context({"traceparent": ""}) is None
        assert telemetry.extract_trace_context({"traceparent": "x" * 1000}) is None
        assert telemetry.extract_trace_context(None) is None
        # A header the propagator cannot parse yields None rather than raising.
        assert telemetry.extract_trace_context({"traceparent": "garbage"}) is None
        with telemetry.span("orphan", parent=None):
            pass
        assert tracer.spans[-1].parent is None

    async def test_publish_outside_a_span_adds_no_field(self, tracer) -> None:  # noqa: ANN001
        bus, redis = make_bus()
        await bus.publish("vp:test", {"n": 2})
        assert "traceparent" not in redis.messages[0][1]

    async def test_tracing_off_is_a_noop(self) -> None:
        telemetry.reset_tracing_for_tests()
        bus, redis = make_bus()
        with telemetry.span("anything") as current:
            assert current is None
            await bus.publish("vp:test", {"n": 3})
        assert list(redis.messages[0][1]) == ["data"]
        assert telemetry.extract_trace_context({"traceparent": "00-a-b-01"}) is None
