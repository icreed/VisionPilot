"""Stage 3 cost records and the hard VLM quota gate. Stub providers only."""

from __future__ import annotations

from typing import Any

import numpy as np
from visionpilot_core import (
    Box,
    Capability,
    Detection,
    RedisKeys,
    TriggerBundleEntry,
    VlmVerdict,
)

from visionpilot_inference.cascade import Cascade, call_cost_micros
from visionpilot_inference.providers import ProviderError
from visionpilot_inference.router import ModelRouter
from visionpilot_inference.worker import InferenceWorker

FRAME = np.zeros((720, 1280, 3), dtype=np.uint8)
JPEG = b"\xff\xd8fake\xff\xd9"


class Detector:
    async def detect(self, frames, classes, min_confidence, params):  # noqa: ANN001
        box = Box(x1=0.4, y1=0.5, x2=0.5, y2=0.9)
        return [[Detection(label="person", confidence=0.9, box=box)] for _ in frames]


class Vlm:
    def __init__(self, fail: bool = False) -> None:
        self.calls = 0
        self.fail = fail

    async def judge(self, frame_jpeg, prompt, params):  # noqa: ANN001
        self.calls += 1
        if self.fail:
            raise ProviderError("down")
        return VlmVerdict(matches=True, confidence=0.9, explanation="ok")


class Router(ModelRouter):
    def __init__(self, vlm: Vlm, vlm_params: dict[str, Any]) -> None:
        self.vlm = vlm
        self.vlm_params = vlm_params

    def resolve(self, capability: Capability, preset_id: str):  # noqa: ANN201
        class _R:
            provider_name = "STUB"
            model_ref = "stub"

        resolved = _R()
        if capability is Capability.OBJECT_DETECTION:
            resolved.instance = Detector()  # type: ignore[attr-defined]
            resolved.binding_id = "mb_det"  # type: ignore[attr-defined]
            resolved.params = {}  # type: ignore[attr-defined]
        else:
            resolved.instance = self.vlm  # type: ignore[attr-defined]
            resolved.binding_id = "mb_vlm"  # type: ignore[attr-defined]
            resolved.params = self.vlm_params  # type: ignore[attr-defined]
        return resolved


def trigger() -> TriggerBundleEntry:
    return TriggerBundleEntry.model_validate(
        {
            "id": "trg_1",
            "preset_id": "person_in_zone",
            "enabled": True,
            "confidence_threshold": 0.6,
            "cooldown_seconds": 120,
            "context_prompt": None,
            "config": {},
            "schedule": None,
            "zones": [],
            "plan": {
                "stages": [
                    {"stage": "STAGE_1_DETECT", "classes": ["person"], "min_confidence": 0.4},
                    {"stage": "STAGE_3_VLM", "prompt": "Real?", "max_frames": 1},
                ]
            },
        }
    )


def test_call_cost_reads_binding_param() -> None:
    assert call_cost_micros({"cost_micros_per_call": 1500}) == 1500
    assert call_cost_micros({}) == 0
    assert call_cost_micros({"cost_micros_per_call": "x"}) == 0
    assert call_cost_micros({"cost_micros_per_call": -5}) == 0


async def test_vlm_call_is_recorded_with_cost() -> None:
    vlm = Vlm()
    outcome = await Cascade(Router(vlm, {"cost_micros_per_call": 2500})).run(trigger(), FRAME, JPEG)
    assert vlm.calls == 1
    assert [(u.kind, u.binding_id, u.cost_micros) for u in outcome.usage] == [
        ("vlm", "mb_vlm", 2500)
    ]


async def test_failed_vlm_call_is_still_billed() -> None:
    outcome = await Cascade(Router(Vlm(fail=True), {"cost_micros_per_call": 700})).run(
        trigger(), FRAME, JPEG
    )
    assert outcome.vlm is None
    assert outcome.usage[0].cost_micros == 700


async def test_hard_quota_skips_stage_3_but_keeps_geometry() -> None:
    vlm = Vlm()
    outcome = await Cascade(Router(vlm, {"cost_micros_per_call": 2500})).run(
        trigger(), FRAME, JPEG, vlm_allowed=False
    )
    assert vlm.calls == 0
    assert outcome.usage == []
    assert outcome.publish is True and outcome.detections
    assert any("quota" in e for e in outcome.errors)


class FakeRedisClient:
    def __init__(self, keys: set[str]) -> None:
        self.keys = keys
        self.lookups = 0
        self.fail = False

    async def exists(self, key: str) -> int:
        self.lookups += 1
        if self.fail:
            raise RuntimeError("redis down")
        return 1 if key in self.keys else 0


class FakeBus:
    def __init__(self, client: FakeRedisClient) -> None:
        self.client = client


async def test_worker_reads_block_key_and_caches() -> None:
    worker = InferenceWorker.__new__(InferenceWorker)
    client = FakeRedisClient({RedisKeys.quota_block("org_a", "vlm_calls")})
    worker.bus = FakeBus(client)  # type: ignore[assignment]
    worker._quota_cache = {}
    assert await worker._vlm_blocked("org_a") is True
    assert await worker._vlm_blocked("org_a") is True
    assert client.lookups == 1, "second answer comes from the cache"
    assert await worker._vlm_blocked("org_b") is False


async def test_worker_fails_open_when_redis_is_down() -> None:
    worker = InferenceWorker.__new__(InferenceWorker)
    client = FakeRedisClient(set())
    client.fail = True
    worker.bus = FakeBus(client)  # type: ignore[assignment]
    worker._quota_cache = {}
    assert await worker._vlm_blocked("org_a") is False
