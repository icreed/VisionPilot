"""Evaluation harness core (P6-05) and the custom detector guard rails (P6-08).

A labelled set is a list of short scene descriptions, each marked as one that should raise an
alert (``expected`` true) or not. ``run_eval`` feeds every item through a ``Judge`` with a trigger
configuration (prompt and threshold, plus optional few-shot examples) and reports precision,
recall, F1 and the cost per alert. The judge is the inference provider interface in miniature:
production wires a model binding behind it, tests and ``make eval`` use ``KeywordJudge``, which
is deterministic, offline and reports a simulated per-call cost.

Everything that reaches a judge is untrusted tenant text and is reduced with ``sanitize_text``
first. ``check_detector_text`` is the denylist that keeps identity and biometric detectors out.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from .fewshot import sanitize_text

MAX_ITEM_CHARS = 240
MAX_PROMPT_CHARS = 400
MAX_ITEMS_PER_RUN = 500
MICROS_PER_DOLLAR = 1_000_000

#: Thresholds a custom detector must reach on its evaluation run before it can be published.
MIN_PRECISION = 0.8
MIN_RECALL = 0.7
MIN_EXAMPLES_PER_LABEL = 3
MIN_EVAL_ITEMS = 8
MIN_EVAL_PER_LABEL = 3

_WORD = re.compile(r"[a-z0-9]+")
_STOP = frozenset(
    "a an and are as at be by for from has have in is it of on or the to was with when who "
    "whom this that there their then than into over under near".split()
)

# Identity, biometric and protected-trait inference is not offered as a detector, however it is
# worded. The match is deliberately broad: a false rejection costs a reworded prompt, a false
# acceptance puts a recognition feature in front of real people.
_DENY = re.compile(
    r"\bfac(e|es|ial)\b|\bbiometric|\bfingerprint|\biris\b|\bretina|\bgait\b|\bvoice\s*print"
    r"|\bvoiceprint|\bre-?identif|\bidentif(y|ies|ied|ication)\b|\brecogni[sz](e|es|ed|ing|tion)\b"
    r"|\bwho\s+(is|are|was)\b|\bname\s+of\s+(the\s+)?(person|people|man|woman)\b"
    r"|\bmatch(es|ing)?\s+(a\s+|the\s+)?(person|watchlist|database|photo)"
    r"|\bwatch\s*list\b|\bknown\s+(person|offender|face|individual)"
    r"|\blook\s*alike\b|\bsame\s+person\b|\bethnic|\brace\b|\bracial\b|\breligio"
    r"|\bsexual\s+orientation\b|\bnationality\b|\bage\s+and\s+gender\b|\bgender\b",
    re.IGNORECASE,
)


class DetectorTextRejected(ValueError):
    """The text asks for identity, biometric or protected-trait inference."""


def check_detector_text(*texts: str | None) -> None:
    """Raise ``DetectorTextRejected`` when any text matches the identity or biometric denylist."""
    for text in texts:
        if text and _DENY.search(text):
            raise DetectorTextRejected(
                "Detectors cannot identify people, recognise faces or other biometrics, or infer "
                "protected traits. Describe an activity or object instead."
            )


def clean_item(text: str | None) -> str:
    return sanitize_text(text, MAX_ITEM_CHARS)


def clean_prompt(text: str | None) -> str:
    return sanitize_text(text, MAX_PROMPT_CHARS)


def tokens(text: str) -> frozenset[str]:
    return frozenset(w for w in _WORD.findall(text.lower()) if w not in _STOP and len(w) > 1)


@dataclass(frozen=True, slots=True)
class Judgement:
    #: 0..1 confidence that the description is an event worth alerting on.
    score: float
    #: Cost of this call in millionths of a US dollar (``ModelUsage.cost_micros`` units).
    cost_micros: int = 0


class Judge(Protocol):
    name: str

    async def judge(
        self,
        prompt: str,
        description: str,
        positives: Sequence[str],
        negatives: Sequence[str],
    ) -> Judgement: ...


class KeywordJudge:
    """Offline stand-in for a model. Scores token overlap with the prompt and the positive
    examples, minus half the overlap with the negative examples. Not a detector to ship: it
    exists so the harness, the thresholds and the publish gate are testable without a model."""

    name = "keyword"

    def __init__(self, cost_micros_per_call: int = 1000) -> None:
        self.cost_micros_per_call = max(0, int(cost_micros_per_call))

    @staticmethod
    def _dice(a: frozenset[str], b: frozenset[str]) -> float:
        if not a or not b:
            return 0.0
        return 2 * len(a & b) / (len(a) + len(b))

    async def judge(
        self,
        prompt: str,
        description: str,
        positives: Sequence[str],
        negatives: Sequence[str],
    ) -> Judgement:
        desc = tokens(description)
        pos = max(
            [self._dice(desc, tokens(prompt)), *(self._dice(desc, tokens(p)) for p in positives)]
        )
        neg = max([0.0, *(self._dice(desc, tokens(n)) for n in negatives)])
        score = max(0.0, min(1.0, pos - 0.5 * neg))
        return Judgement(score=round(score, 4), cost_micros=self.cost_micros_per_call)


def build_judge(name: str, *, cost_micros_per_call: int = 1000) -> Judge:
    if name == "keyword":
        return KeywordJudge(cost_micros_per_call)
    raise ProviderNotConfigured(
        f"Evaluation provider {name!r} is not available. Set EVAL_PROVIDER=keyword."
    )


class ProviderNotConfigured(RuntimeError):
    pass


@dataclass(slots=True)
class EvalMetrics:
    total: int
    tp: int
    fp: int
    fn: int
    tn: int
    alerts: int
    precision: float | None
    recall: float | None
    f1: float | None
    cost_micros: int
    cost_per_alert_micros: int | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "tp": self.tp,
            "fp": self.fp,
            "fn": self.fn,
            "tn": self.tn,
            "alerts": self.alerts,
            "precision": self.precision,
            "recall": self.recall,
            "f1": self.f1,
            "costMicros": self.cost_micros,
            "costPerAlertMicros": self.cost_per_alert_micros,
        }


def compute_metrics(outcomes: Sequence[tuple[bool, bool]], cost_micros: int) -> EvalMetrics:
    """``outcomes`` are ``(expected, alerted)`` pairs. Undefined ratios are ``None``, not 0."""
    tp = sum(1 for e, a in outcomes if e and a)
    fp = sum(1 for e, a in outcomes if not e and a)
    fn = sum(1 for e, a in outcomes if e and not a)
    tn = len(outcomes) - tp - fp - fn
    alerts = tp + fp
    precision = round(tp / alerts, 4) if alerts else None
    recall = round(tp / (tp + fn), 4) if tp + fn else None
    f1 = (
        round(2 * precision * recall / (precision + recall), 4)
        if precision is not None and recall is not None and precision + recall > 0
        else (0.0 if precision is not None and recall is not None else None)
    )
    return EvalMetrics(
        total=len(outcomes),
        tp=tp,
        fp=fp,
        fn=fn,
        tn=tn,
        alerts=alerts,
        precision=precision,
        recall=recall,
        f1=f1,
        cost_micros=cost_micros,
        cost_per_alert_micros=(cost_micros // alerts) if alerts else None,
    )


async def run_eval(
    judge: Judge,
    items: Sequence[tuple[str, bool]],
    *,
    prompt: str,
    threshold: float,
    positives: Sequence[str] = (),
    negatives: Sequence[str] = (),
) -> EvalMetrics:
    """Judge every ``(description, expected)`` item. An alert is a score at or above threshold."""
    clean_prompt_text = clean_prompt(prompt)
    pos = [clean_item(p) for p in positives]
    neg = [clean_item(n) for n in negatives]
    outcomes: list[tuple[bool, bool]] = []
    cost = 0
    for description, expected in items[:MAX_ITEMS_PER_RUN]:
        result = await judge.judge(clean_prompt_text, clean_item(description), pos, neg)
        cost += max(0, int(result.cost_micros))
        outcomes.append((bool(expected), result.score >= threshold))
    return compute_metrics(outcomes, cost)


def passes_thresholds(
    metrics: dict[str, Any],
    *,
    min_precision: float = MIN_PRECISION,
    min_recall: float = MIN_RECALL,
) -> bool:
    p, r = metrics.get("precision"), metrics.get("recall")
    return p is not None and r is not None and p >= min_precision and r >= min_recall


def format_micros(value: int | None) -> str:
    if value is None:
        return "n/a"
    return f"${value / MICROS_PER_DOLLAR:.6f}"
