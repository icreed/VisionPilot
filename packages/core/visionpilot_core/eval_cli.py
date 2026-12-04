"""``python -m visionpilot_core.eval_cli``: run the bundled fixtures offline (``make eval``).

Uses the keyword judge, so it needs no database, network, key or model. Prints precision, recall,
F1 and cost per alert for every preset. Exits 1 when a fixture falls below the publish thresholds,
which catches a harness regression.
"""

from __future__ import annotations

import asyncio
import sys

from .eval_fixtures import FIXTURES
from .evaluation import (
    MIN_PRECISION,
    MIN_RECALL,
    KeywordJudge,
    format_micros,
    run_eval,
)


def _fmt(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.2f}"


async def _main() -> int:
    judge = KeywordJudge()
    failed = 0
    print(f"{'preset':<16} {'n':>3} {'precision':>9} {'recall':>7} {'f1':>5} {'cost/alert':>12}")
    for preset_id, fixture in FIXTURES.items():
        metrics = await run_eval(
            judge,
            fixture["items"],
            prompt=fixture["prompt"],
            threshold=fixture["threshold"],
        )
        print(
            f"{preset_id:<16} {metrics.total:>3} {_fmt(metrics.precision):>9} "
            f"{_fmt(metrics.recall):>7} {_fmt(metrics.f1):>5} "
            f"{format_micros(metrics.cost_per_alert_micros):>12}"
        )
        if (
            metrics.precision is None
            or metrics.recall is None
            or metrics.precision < MIN_PRECISION
            or metrics.recall < MIN_RECALL
        ):
            failed += 1
    print("judge: keyword (offline, simulated cost)")
    return 1 if failed else 0


def main() -> None:
    sys.exit(asyncio.run(_main()))


if __name__ == "__main__":
    main()
