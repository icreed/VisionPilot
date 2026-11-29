"""Shared helpers for the load test scenarios: statistics, criteria and the result record."""

from __future__ import annotations

import json
import math
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CRITERIA_FILE = Path(__file__).with_name("criteria.json")


def percentile(values: Sequence[float], pct: float) -> float:
    """Nearest-rank percentile. Empty input gives NaN so a scenario cannot pass on no data."""
    if not values:
        return math.nan
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100 * len(ordered)))
    return ordered[min(rank, len(ordered)) - 1]


def load_criteria(scenario: str, path: Path = CRITERIA_FILE) -> dict[str, dict[str, float]]:
    data = json.loads(path.read_text())
    if scenario not in data:
        raise KeyError(f"no criteria for scenario {scenario!r}")
    return {k: v for k, v in data[scenario].items()}


def evaluate(measured: dict[str, float], criteria: dict[str, dict[str, float]]) -> list[str]:
    """Return one failure message per missed criterion. A missing or NaN measurement fails."""
    failures: list[str] = []
    for name, rule in criteria.items():
        value = measured.get(name)
        if value is None or (isinstance(value, float) and math.isnan(value)):
            failures.append(f"{name}: not measured")
            continue
        if "max" in rule and value > rule["max"]:
            failures.append(f"{name}: {value} > max {rule['max']}")
        if "min" in rule and value < rule["min"]:
            failures.append(f"{name}: {value} < min {rule['min']}")
    return failures


@dataclass
class Result:
    scenario: str
    measured: dict[str, float] = field(default_factory=dict)
    failures: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    started_at: float = field(default_factory=time.time)

    @property
    def passed(self) -> bool:
        return not self.failures

    def finish(self, criteria: dict[str, dict[str, float]]) -> Result:
        self.failures = evaluate(self.measured, criteria)
        return self

    def to_json(self) -> dict[str, Any]:
        return {
            "scenario": self.scenario,
            "passed": self.passed,
            "measured": self.measured,
            "failures": self.failures,
            "notes": self.notes,
            "startedAt": self.started_at,
            "finishedAt": time.time(),
        }
