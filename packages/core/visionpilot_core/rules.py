"""Rule conditions: a small, bounded expression language that never executes code.

Grammar (lowercase keywords)::

    expr    := and_expr ("or" and_expr)*
    and_expr:= unary ("and" unary)*
    unary   := "not" unary | cmp
    cmp     := operand (("==" | "!=" | "<" | "<=" | ">" | ">=") operand)?
    operand := literal | variable | call | "(" expr ")"

The text is tokenised with a fixed regular expression and parsed by recursive descent into plain
tuples. Nothing is passed to ``eval``, ``exec``, ``compile`` or ``getattr``. Variables and
functions come from the whitelists below, function arguments must be literals, and every operand
is type checked at parse time so a malformed rule is rejected when it is saved, not when an alert
is due. Size, token count, nesting depth and look-back windows are all capped, which also bounds
the data the evaluator has to load.

The evaluator is pure: it reads a :class:`Facts` snapshot the caller loaded from the database, so
it has no I/O and is cheap to run per event.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .contracts import Schedule
from .enums import ArmingMode, SensorKind
from .schedule import is_within_schedule

MAX_EXPRESSION_CHARS = 500
MAX_TOKENS = 120
MAX_DEPTH = 8
MAX_STRING_CHARS = 60
#: Longest look-back a function may ask for. Bounds the recent-event query.
MAX_WINDOW_SECONDS = 3600

BOOL, STR, NUM = "bool", "str", "num"


class ExpressionError(ValueError):
    """The expression is invalid or exceeds a limit. The message is safe to show to the user."""


# ---------------------------------------------------------------- whitelists

#: variable path -> type
VARIABLES: dict[str, str] = {
    "arming.mode": STR,
    "time.hour": NUM,
    "time.minute": NUM,
    "time.weekday": NUM,
    "camera.name": STR,
    "trigger.preset": STR,
    "detections.count": NUM,
    "detections.max_confidence": NUM,
}

#: name -> (argument types, number of optional trailing arguments)
FUNCTIONS: dict[str, tuple[tuple[str, ...], int]] = {
    "detected": ((STR, NUM), 1),
    "in_zone": ((STR,), 0),
    "sensor_active": ((STR,), 0),
    "sensor_active_within": ((STR, NUM), 0),
    "any_sensor_active": ((STR,), 0),
    "recent_event": ((STR, NUM, STR), 1),
    "sensor_then_event": ((STR, STR, NUM), 0),
}
#: argument positions holding a number of seconds, capped at MAX_WINDOW_SECONDS
_WINDOW_ARG = {
    "sensor_active_within": 1,
    "recent_event": 1,
    "sensor_then_event": 2,
}

_TOKEN = re.compile(
    r"""\s*(?:
        (?P<num>\d+(?:\.\d+)?)
      | (?P<str>"[^"\\\n]*"|'[^'\\\n]*')
      | (?P<ident>[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)
      | (?P<op>==|!=|<=|>=|<|>|\(|\)|,)
    )""",
    re.VERBOSE,
)
_KEYWORDS = {"and", "or", "not", "true", "false"}

# Node shapes (tuples, all immutable):
#   ("lit", type, value)  ("var", path)  ("call", name, args)  ("not", x)
#   ("and", [x...])  ("or", [x...])  ("cmp", op, left, right)
Node = tuple[Any, ...]


@dataclass(frozen=True, slots=True)
class Compiled:
    """A validated expression plus what it needs loaded."""

    source: str
    root: Node
    #: Longest look-back in seconds over all functions. 0 when no history is used.
    window_seconds: int
    uses_sensors: bool
    uses_events: bool


def _tokenise(text: str) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    pos = 0
    text = text.rstrip()
    while pos < len(text):
        match = _TOKEN.match(text, pos)
        if match is None or match.end() == pos:
            raise ExpressionError(f"Unexpected character at position {pos + 1}")
        kind = match.lastgroup or ""
        value = match.group(kind)
        if kind == "str" and len(value) - 2 > MAX_STRING_CHARS:
            raise ExpressionError(f"String literal longer than {MAX_STRING_CHARS} characters")
        tokens.append((kind, value))
        if len(tokens) > MAX_TOKENS:
            raise ExpressionError(f"Expression has more than {MAX_TOKENS} tokens")
        pos = match.end()
    return tokens


class _Parser:
    def __init__(self, tokens: list[tuple[str, str]]) -> None:
        self.tokens = tokens
        self.i = 0
        self.window = 0
        self.sensors = False
        self.events = False

    def _peek(self) -> tuple[str, str] | None:
        return self.tokens[self.i] if self.i < len(self.tokens) else None

    def _next(self) -> tuple[str, str]:
        token = self._peek()
        if token is None:
            raise ExpressionError("Unexpected end of expression")
        self.i += 1
        return token

    def _is(self, value: str) -> bool:
        token = self._peek()
        return token is not None and token[1] == value and token[0] in ("ident", "op")

    def _expect(self, value: str) -> None:
        if not self._is(value):
            raise ExpressionError(f"Expected '{value}'")
        self.i += 1

    def parse(self) -> Node:
        if not self.tokens:
            raise ExpressionError("Expression is empty")
        node = self._or(1)
        if self._peek() is not None:
            raise ExpressionError(f"Unexpected '{self._peek()[1]}'")  # type: ignore[index]
        if _type(node) != BOOL:
            raise ExpressionError("Expression must evaluate to true or false")
        return node

    def _boolean(self, node: Node, word: str) -> Node:
        if _type(node) != BOOL:
            raise ExpressionError(f"'{word}' needs true or false operands")
        return node

    def _or(self, depth: int) -> Node:
        if depth > MAX_DEPTH:
            raise ExpressionError(f"Expression nested deeper than {MAX_DEPTH}")
        parts = [self._and(depth)]
        while self._is("or"):
            self.i += 1
            parts.append(self._and(depth))
        if len(parts) == 1:
            return parts[0]
        return ("or", [self._boolean(p, "or") for p in parts])

    def _and(self, depth: int) -> Node:
        parts = [self._unary(depth)]
        while self._is("and"):
            self.i += 1
            parts.append(self._unary(depth))
        if len(parts) == 1:
            return parts[0]
        return ("and", [self._boolean(p, "and") for p in parts])

    def _unary(self, depth: int) -> Node:
        if self._is("not"):
            self.i += 1
            if depth + 1 > MAX_DEPTH:
                raise ExpressionError(f"Expression nested deeper than {MAX_DEPTH}")
            return ("not", self._boolean(self._unary(depth + 1), "not"))
        return self._cmp(depth)

    def _cmp(self, depth: int) -> Node:
        left = self._operand(depth)
        token = self._peek()
        if (
            token is not None
            and token[0] == "op"
            and token[1] in ("==", "!=", "<", "<=", ">", ">=")
        ):
            self.i += 1
            right = self._operand(depth)
            lt, rt = _type(left), _type(right)
            if lt != rt:
                raise ExpressionError(f"Cannot compare {lt} with {rt}")
            if token[1] not in ("==", "!=") and lt != NUM:
                raise ExpressionError(f"'{token[1]}' only compares numbers")
            return ("cmp", token[1], left, right)
        return left

    def _operand(self, depth: int) -> Node:
        kind, value = self._next()
        if kind == "num":
            return ("lit", NUM, float(value))
        if kind == "str":
            return ("lit", STR, value[1:-1])
        if kind == "op" and value == "(":
            node = self._or(depth + 1)
            self._expect(")")
            return node
        if kind == "ident":
            if value in ("true", "false"):
                return ("lit", BOOL, value == "true")
            if value in _KEYWORDS:
                raise ExpressionError(f"Unexpected '{value}'")
            if self._is("("):
                return self._call(value)
            if value not in VARIABLES:
                raise ExpressionError(f"Unknown variable '{value}'")
            return ("var", value)
        raise ExpressionError(f"Unexpected '{value}'")

    def _call(self, name: str) -> Node:
        spec = FUNCTIONS.get(name)
        if spec is None:
            raise ExpressionError(f"Unknown function '{name}'")
        types, optional = spec
        self._expect("(")
        args: list[Node] = []
        if not self._is(")"):
            while True:
                arg = self._operand(MAX_DEPTH)
                if arg[0] != "lit":
                    raise ExpressionError(f"Arguments of {name}() must be literal values")
                args.append(arg)
                if self._is(","):
                    self.i += 1
                    continue
                break
        self._expect(")")
        if not (len(types) - optional <= len(args) <= len(types)):
            raise ExpressionError(f"Wrong number of arguments for {name}()")
        for index, arg in enumerate(args):
            if arg[1] != types[index]:
                raise ExpressionError(f"Argument {index + 1} of {name}() must be a {types[index]}")
        window_at = _WINDOW_ARG.get(name)
        if window_at is not None:
            seconds = args[window_at][2]
            if not 0 < seconds <= MAX_WINDOW_SECONDS:
                raise ExpressionError(f"Window must be 1 to {MAX_WINDOW_SECONDS} seconds")
            self.window = max(self.window, int(seconds))
        if name == "any_sensor_active" and str(args[0][2]).upper() not in {
            k.value for k in SensorKind
        }:
            raise ExpressionError("Sensor kind must be contact, motion or smoke")
        if name == "detected" and len(args) == 2 and not 0 <= args[1][2] <= 1:
            raise ExpressionError("Confidence must be between 0 and 1")
        if name.startswith(("sensor", "any_sensor")):
            self.sensors = True
        if name in ("recent_event", "sensor_then_event"):
            self.events = True
        return ("call", name, args)


def _type(node: Node) -> str:
    kind = node[0]
    if kind == "lit":
        return node[1]
    if kind == "var":
        return VARIABLES[node[1]]
    return BOOL


def parse_expression(text: str) -> Compiled:
    """Validate ``text`` and return its compiled form. Raises :class:`ExpressionError`."""
    if not isinstance(text, str):
        raise ExpressionError("Expression must be text")
    if len(text) > MAX_EXPRESSION_CHARS:
        raise ExpressionError(f"Expression longer than {MAX_EXPRESSION_CHARS} characters")
    parser = _Parser(_tokenise(text))
    root = parser.parse()
    return Compiled(text, root, parser.window, parser.sensors, parser.events)


# ---------------------------------------------------------------- facts and evaluation


@dataclass(frozen=True, slots=True)
class SensorFact:
    kind: str
    active: bool
    #: When the input last went active. ``None`` if it never has.
    last_active_at: datetime | None


@dataclass(frozen=True, slots=True)
class EventFact:
    camera_name: str
    preset_id: str
    at: datetime


@dataclass(slots=True)
class Facts:
    """Everything an expression may look at. Names are matched case-insensitively."""

    now: datetime
    arming_mode: str = ArmingMode.HOME.value
    tz: str = "UTC"
    camera_name: str = ""
    preset_id: str = ""
    zones: frozenset[str] = frozenset()
    #: (label, confidence) for the event under evaluation. Empty for standalone rules.
    detections: tuple[tuple[str, float], ...] = ()
    sensors: dict[str, SensorFact] = field(default_factory=dict)
    events: list[EventFact] = field(default_factory=list)


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def _variable(path: str, facts: Facts) -> Any:
    if path == "arming.mode":
        return facts.arming_mode.lower()
    if path.startswith("time."):
        local = facts.now.astimezone(_zone(facts.tz))
        return float(
            {
                "time.hour": local.hour,
                "time.minute": local.minute,
                "time.weekday": local.isoweekday(),
            }[path]
        )
    if path == "camera.name":
        return facts.camera_name.casefold()
    if path == "trigger.preset":
        return facts.preset_id.casefold()
    if path == "detections.count":
        return float(len(facts.detections))
    return max((c for _, c in facts.detections), default=0.0)


def _call(name: str, args: list[Any], facts: Facts) -> bool:
    now = facts.now
    if name == "detected":
        label = args[0].casefold()
        floor = args[1] if len(args) > 1 else 0.0
        return any(lbl.casefold() == label and conf >= floor for lbl, conf in facts.detections)
    if name == "in_zone":
        return args[0].casefold() in {z.casefold() for z in facts.zones}
    sensors = {k.casefold(): v for k, v in facts.sensors.items()}
    if name == "sensor_active":
        sensor = sensors.get(args[0].casefold())
        return bool(sensor and sensor.active)
    if name == "any_sensor_active":
        kind = args[0].upper()
        return any(s.active and s.kind == kind for s in sensors.values())
    if name == "sensor_active_within":
        sensor = sensors.get(args[0].casefold())
        if sensor is None or sensor.last_active_at is None:
            return False
        age = (now - sensor.last_active_at).total_seconds()
        return 0 <= age <= args[1]
    if name == "recent_event":
        camera = args[0].casefold()
        preset = args[2].casefold() if len(args) > 2 else None
        return any(
            e.camera_name.casefold() == camera
            and (preset is None or e.preset_id.casefold() == preset)
            and 0 <= (now - e.at).total_seconds() <= args[1]
            for e in facts.events
        )
    # sensor_then_event: the sensor went active first, the camera event followed within the window.
    sensor = sensors.get(args[0].casefold())
    if sensor is None or sensor.last_active_at is None:
        return False
    camera = args[1].casefold()
    return any(
        e.camera_name.casefold() == camera
        and 0 <= (e.at - sensor.last_active_at).total_seconds() <= args[2]
        and e.at <= now
        for e in facts.events
    )


def _eval(node: Node, facts: Facts) -> Any:
    kind = node[0]
    if kind == "lit":
        return node[2].casefold() if node[1] == STR else node[2]
    if kind == "var":
        return _variable(node[1], facts)
    if kind == "call":
        return _call(node[1], [a[2] for a in node[2]], facts)
    if kind == "not":
        return not _eval(node[1], facts)
    if kind == "and":
        return all(_eval(n, facts) for n in node[1])
    if kind == "or":
        return any(_eval(n, facts) for n in node[1])
    op, left, right = node[1], _eval(node[2], facts), _eval(node[3], facts)
    if op == "==":
        return left == right
    if op == "!=":
        return left != right
    if op == "<":
        return left < right
    if op == "<=":
        return left <= right
    if op == ">":
        return left > right
    return left >= right


def evaluate(compiled: Compiled, facts: Facts) -> bool:
    """Evaluate a compiled expression. Never raises for valid input."""
    return bool(_eval(compiled.root, facts))


def rule_applies(
    compiled: Compiled,
    facts: Facts,
    *,
    modes: list[str] | None = None,
    schedule: dict[str, Any] | None = None,
) -> bool:
    """Arming mode, weekly schedule, then the condition, cheapest first.

    ``modes`` empty or ``None`` means every mode. The schedule is evaluated in its own time zone,
    falling back to ``facts.tz``, so a window follows the wall clock across DST changes.
    """
    if modes and facts.arming_mode.upper() not in {m.upper() for m in modes}:
        return False
    if schedule:
        if not is_within_schedule(Schedule.model_validate(schedule), facts.now, facts.tz):
            return False
    return evaluate(compiled, facts)
