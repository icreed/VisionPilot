"""Deduplication, idempotency, and retry backoff.

Two jobs that are often conflated:

- ``build_dedup_key`` collapses many frames of ONE occurrence into ONE Event. A person
  walking through a zone at 3fps produces dozens of matching frames; users want one alert.
- ``build_idempotency_key`` guarantees one delivery per (event, action, target) even if
  the queue redelivers or a worker dies mid-send. Without it, an at-least-once bus turns
  into duplicate 3am phone calls.
"""

from __future__ import annotations

import hashlib
import random

from .constants import DEDUP_BUCKET_SECONDS


def time_bucket(at_ms: int, bucket_seconds: int = DEDUP_BUCKET_SECONDS) -> int:
    return at_ms // (bucket_seconds * 1000)


def build_dedup_key(
    trigger_id: str,
    captured_at_ms: int,
    bucket_seconds: int = DEDUP_BUCKET_SECONDS,
) -> str:
    """Stable key for (trigger, coarse time window).

    Narrower buckets mean more events; wider risks merging two genuinely distinct
    incidents into one alert.
    """
    bucket = time_bucket(captured_at_ms, bucket_seconds)
    digest = hashlib.sha256(f"{trigger_id}:{bucket}".encode())
    return digest.hexdigest()[:32]


def build_idempotency_key(event_id: str, trigger_action_id: str, target: str) -> str:
    return hashlib.sha256(f"{event_id}:{trigger_action_id}:{target}".encode()).hexdigest()


def backoff_delay_seconds(
    attempt: int,
    base_seconds: float = 2.0,
    cap_seconds: float = 300.0,
) -> float:
    """Exponential backoff with full jitter.

    Jitter matters specifically here: a provider outage fails every pending delivery at
    once, and without it they all retry in lockstep and hammer the provider the moment it
    recovers.
    """
    exponential = min(cap_seconds, base_seconds * (2 ** max(0, attempt - 1)))
    return random.uniform(0, exponential)
