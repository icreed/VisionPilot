"""Rule expressions: parser limits, no code execution, schedules across DST, fusion windows."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from visionpilot_core.devices import protocol
from visionpilot_core.rules import (
    MAX_DEPTH,
    MAX_EXPRESSION_CHARS,
    MAX_TOKENS,
    EventFact,
    ExpressionError,
    Facts,
    SensorFact,
    evaluate,
    parse_expression,
    rule_applies,
)

NOW = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)


def run(text: str, **kw) -> bool:  # noqa: ANN003
    return evaluate(parse_expression(text), Facts(now=kw.pop("now", NOW), **kw))


class TestParser:
    def test_boolean_logic_and_precedence(self) -> None:
        assert run("true or false and false") is True
        assert run("(true or false) and false") is False
        assert run("not false and true") is True

    def test_variables_and_comparisons(self) -> None:
        assert run('arming.mode == "away"', arming_mode="AWAY") is True
        assert run('arming.mode != "away"', arming_mode="HOME") is True
        assert run("time.hour >= 22 or time.hour < 6", now=NOW.replace(hour=23)) is True
        assert run("detections.count >= 2", detections=(("person", 0.9), ("car", 0.5))) is True
        assert run("time.weekday == 2") is True

    def test_time_variables_use_the_given_zone(self) -> None:
        # 12:00 UTC is 08:00 in New York in March (EDT).
        assert run("time.hour == 8", tz="America/New_York") is True

    @pytest.mark.parametrize(
        "text",
        [
            "",
            "   ",
            "__import__('os').system('id')",
            "open('/etc/passwd')",
            "().__class__",
            "arming.mode.__class__ == 'x'",
            "lambda: 1",
            "1 + 1",
            "true; false",
            "unknown.var == 1",
            "nosuch('x')",
            "arming.mode == 1",
            'arming.mode < "x"',
            "1",
            '"x"',
            "true and 1",
            "not 1",
            "sensor_active(1)",
            "sensor_active()",
            "sensor_active('a', 'b')",
            "sensor_active(arming.mode)",
            "sensor_active_within('a', 0)",
            "sensor_active_within('a', 99999)",
            "any_sensor_active('laser')",
            "detected('person', 2)",
            "recent_event('cam', 30",
            "true and",
            "(true",
            "true)",
            "'unterminated",
            r"'back\slash'",
            "a" * 20,
        ],
    )
    def test_rejects_invalid_or_hostile_text(self, text: str) -> None:
        with pytest.raises(ExpressionError):
            parse_expression(text)

    def test_size_token_and_depth_limits(self) -> None:
        with pytest.raises(ExpressionError, match="longer"):
            parse_expression("true or " * (MAX_EXPRESSION_CHARS // 8 + 1) + "true")
        with pytest.raises(ExpressionError, match="tokens"):
            parse_expression("true or " * (MAX_TOKENS // 2 + 1) + "true")
        ok = "(" * (MAX_DEPTH - 1) + "true" + ")" * (MAX_DEPTH - 1)
        assert parse_expression(ok)
        deep = "(" * (MAX_DEPTH + 1) + "true" + ")" * (MAX_DEPTH + 1)
        with pytest.raises(ExpressionError, match="nested"):
            parse_expression(deep)
        with pytest.raises(ExpressionError, match="nested"):
            parse_expression("not " * (MAX_DEPTH + 2) + "true")
        with pytest.raises(ExpressionError, match="longer"):
            parse_expression("detected('" + "x" * 100 + "')")

    def test_non_text_is_rejected(self) -> None:
        with pytest.raises(ExpressionError):
            parse_expression(None)  # type: ignore[arg-type]

    def test_window_and_requirements_are_reported(self) -> None:
        compiled = parse_expression(
            "sensor_then_event('Door', 'Hall', 30) and recent_event('Hall', 120)"
        )
        assert compiled.window_seconds == 120
        assert compiled.uses_sensors and compiled.uses_events
        plain = parse_expression("true")
        assert plain.window_seconds == 0 and not plain.uses_sensors and not plain.uses_events


class TestFunctions:
    def test_detections_and_zones(self) -> None:
        facts = {"detections": (("Person", 0.8),), "zones": frozenset({"Hallway"})}
        assert run("detected('person')", **facts) is True
        assert run("detected('person', 0.9)", **facts) is False
        assert run("in_zone('hallway')", **facts) is True
        assert run("in_zone('garage')", **facts) is False

    def test_sensor_state(self) -> None:
        sensors = {
            "Front door": SensorFact("CONTACT", True, NOW - timedelta(seconds=10)),
            "Smoke": SensorFact("SMOKE", False, None),
        }
        assert run("sensor_active('front DOOR')", sensors=sensors) is True
        assert run("sensor_active('missing')", sensors=sensors) is False
        assert run("any_sensor_active('contact')", sensors=sensors) is True
        assert run("any_sensor_active('smoke')", sensors=sensors) is False
        assert run("sensor_active_within('Front door', 30)", sensors=sensors) is True
        assert run("sensor_active_within('Front door', 5)", sensors=sensors) is False
        assert run("sensor_active_within('Smoke', 30)", sensors=sensors) is False


class TestFusion:
    """Door opened while away AND person on the hallway camera within 30 seconds."""

    RULE = (
        'arming.mode == "away" and sensor_then_event("Front door", "Hallway", 30) '
        'and recent_event("Hallway", 30, "person")'
    )

    def facts(self, door_ago: int, person_ago: int, mode: str = "AWAY") -> Facts:
        door = NOW - timedelta(seconds=door_ago)
        return Facts(
            now=NOW,
            arming_mode=mode,
            sensors={"Front door": SensorFact("CONTACT", True, door)},
            events=[EventFact("Hallway", "person", NOW - timedelta(seconds=person_ago))],
        )

    def test_fires_inside_the_window(self) -> None:
        assert evaluate(parse_expression(self.RULE), self.facts(20, 5)) is True

    def test_does_not_fire_outside_the_window(self) -> None:
        assert evaluate(parse_expression(self.RULE), self.facts(60, 5)) is False
        assert evaluate(parse_expression(self.RULE), self.facts(20, 40)) is False

    def test_order_matters_for_sequences(self) -> None:
        # The person was seen 25 s ago, the door only opened 10 s ago: not "door then person".
        assert evaluate(parse_expression(self.RULE), self.facts(10, 25)) is False

    def test_other_mode_does_not_fire(self) -> None:
        assert evaluate(parse_expression(self.RULE), self.facts(20, 5, mode="HOME")) is False

    def test_other_camera_does_not_corroborate(self) -> None:
        facts = self.facts(20, 5)
        facts.events = [EventFact("Garage", "person", NOW - timedelta(seconds=5))]
        assert evaluate(parse_expression(self.RULE), facts) is False


class TestSchedulesAcrossDst:
    """Weekly windows follow the wall clock, not a fixed UTC offset."""

    NIGHT = {
        "tz": "America/New_York",
        "days": [1, 2, 3, 4, 5, 6, 7],
        "ranges": [{"from": "22:00", "to": "06:00"}],
    }
    WORK = {
        "tz": "Europe/London",
        "days": [1, 2, 3, 4, 5],
        "ranges": [{"from": "09:00", "to": "17:00"}],
    }

    def active(self, schedule: dict, when: datetime) -> bool:
        return rule_applies(parse_expression("true"), Facts(now=when), schedule=schedule)

    def test_new_york_spring_forward(self) -> None:
        # 2026-03-08: clocks jump 02:00 -> 03:00 EST->EDT. 22:30 local the evening before and
        # 06:30 local after the change are on opposite sides of the window edge.
        assert self.active(self.NIGHT, datetime(2026, 3, 9, 3, 30, tzinfo=UTC)) is True  # 23:30 EDT
        assert (
            self.active(self.NIGHT, datetime(2026, 3, 9, 10, 30, tzinfo=UTC)) is False
        )  # 06:30 EDT
        assert self.active(self.NIGHT, datetime(2026, 3, 9, 9, 30, tzinfo=UTC)) is True  # 05:30 EDT
        # Before the change the same UTC hour is an hour later on the wall clock (EST).
        assert (
            self.active(self.NIGHT, datetime(2026, 3, 7, 10, 30, tzinfo=UTC)) is True
        )  # 05:30 EST
        # The wall clock edge at 06:00 moves by one UTC hour across the change.
        assert (
            self.active(self.NIGHT, datetime(2026, 3, 7, 11, 30, tzinfo=UTC)) is False
        )  # 06:30 EST
        assert (
            self.active(self.NIGHT, datetime(2026, 3, 9, 10, 30, tzinfo=UTC)) is False
        )  # 06:30 EDT
        assert self.active(self.NIGHT, datetime(2026, 3, 9, 9, 59, tzinfo=UTC)) is True  # 05:59 EDT

    def test_new_york_fall_back(self) -> None:
        # 2026-11-01: 01:30 happens twice and both are inside a 22:00-06:00 window.
        assert (
            self.active(self.NIGHT, datetime(2026, 11, 1, 5, 30, tzinfo=UTC)) is True
        )  # 01:30 EDT
        assert (
            self.active(self.NIGHT, datetime(2026, 11, 1, 6, 30, tzinfo=UTC)) is True
        )  # 01:30 EST
        # 06:30 EST is outside, 05:30 EST is inside.
        assert self.active(self.NIGHT, datetime(2026, 11, 1, 11, 30, tzinfo=UTC)) is False
        assert self.active(self.NIGHT, datetime(2026, 11, 1, 10, 30, tzinfo=UTC)) is True

    def test_london_workday_edge_moves_in_utc_when_bst_starts(self) -> None:
        # 2026-03-29 BST starts. Monday 2026-03-30 09:00 local is 08:00 UTC.
        assert self.active(self.WORK, datetime(2026, 3, 30, 7, 59, tzinfo=UTC)) is False
        assert self.active(self.WORK, datetime(2026, 3, 30, 8, 0, tzinfo=UTC)) is True
        # The Friday before is still GMT: 09:00 local is 09:00 UTC.
        assert self.active(self.WORK, datetime(2026, 3, 27, 8, 59, tzinfo=UTC)) is False
        assert self.active(self.WORK, datetime(2026, 3, 27, 9, 0, tzinfo=UTC)) is True

    def test_weekday_applies_in_the_schedule_zone(self) -> None:
        # Sunday 23:30 UTC is already Monday 09:30 in Sydney.
        sydney = {
            "tz": "Australia/Sydney",
            "days": [1],
            "ranges": [{"from": "09:00", "to": "17:00"}],
        }
        assert self.active(sydney, datetime(2026, 3, 8, 23, 30, tzinfo=UTC)) is True

    def test_falls_back_to_facts_zone_and_unknown_zone_stays_active(self) -> None:
        schedule = {"ranges": [{"from": "08:00", "to": "09:00"}]}
        facts = Facts(now=NOW, tz="America/New_York")  # 08:00 EDT
        assert rule_applies(parse_expression("true"), facts, schedule=schedule) is True
        bogus = {"tz": "Mars/Base", "ranges": [{"from": "12:00", "to": "13:00"}]}
        assert self.active(bogus, NOW) is True  # falls back to UTC

    def test_modes_gate_before_the_condition(self) -> None:
        compiled = parse_expression("true")
        assert rule_applies(compiled, Facts(now=NOW, arming_mode="NIGHT"), modes=["NIGHT"])
        assert not rule_applies(
            compiled, Facts(now=NOW, arming_mode="HOME"), modes=["NIGHT", "AWAY"]
        )
        assert rule_applies(compiled, Facts(now=NOW, arming_mode="HOME"), modes=[])


class TestSensorReportSigning:
    KEY = b"k" * 32

    def test_reports_without_sensors_keep_their_signature_bytes(self) -> None:
        report = protocol.build_state_report(self.KEY, device_id="dev_1", relay_on=False, now=NOW)
        assert b"sensors" not in protocol.canonical_json(protocol._unsigned(report))
        assert protocol.signature_valid(self.KEY, report)

    def test_sensor_readings_are_signed(self) -> None:
        report = protocol.build_state_report(
            self.KEY,
            device_id="dev_1",
            relay_on=False,
            now=NOW,
            sensors=[protocol.SensorReading(name="Front door", kind="CONTACT", active=True)],
        )
        assert protocol.signature_valid(self.KEY, report)
        forged = report.model_copy(
            update={
                "sensors": [protocol.SensorReading(name="Front door", kind="CONTACT", active=False)]
            }
        )
        assert not protocol.signature_valid(self.KEY, forged)
