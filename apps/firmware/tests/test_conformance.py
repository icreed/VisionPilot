"""Cross-check: the vectors the firmware is tested against verify with the platform protocol.

The C++ host tests (``make firmware-test``) run the same file through the firmware code, so a
pass on both sides means firmware and server agree on canonical JSON, signatures, and the
accept or reject decision for every case.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from visionpilot_core.devices import protocol

FIRMWARE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(FIRMWARE / "tools"))

import gen_vectors  # noqa: E402

VECTORS = json.loads((FIRMWARE / "test" / "vectors.json").read_text(encoding="utf-8"))
KEY = bytes.fromhex(VECTORS["key_hex"])
DEVICE = VECTORS["device_id"]
NOW = datetime.fromtimestamp(VECTORS["now"], UTC)


def test_committed_vectors_are_current() -> None:
    assert gen_vectors.render() == (FIRMWARE / "test" / "vectors.json").read_text(encoding="utf-8")


def test_core_copy_matches() -> None:
    core_copy = FIRMWARE.parents[1] / "packages" / "core" / "tests" / "firmware_vectors.json"
    assert core_copy.read_text(encoding="utf-8") == (FIRMWARE / "test" / "vectors.json").read_text(
        encoding="utf-8"
    )


@pytest.mark.parametrize("case", VECTORS["canonical"])
def test_canonical_form(case: dict) -> None:
    assert protocol.canonical_json(json.loads(case["input"])).decode() == case["expected"]


def test_command_vectors_decide_like_the_platform() -> None:
    nonces = protocol.NonceWindow()
    seen_ok = 0
    for case in VECTORS["commands"]:
        envelope = protocol.parse_command(case["message"])
        if envelope is None:
            assert case["expect"] == "malformed", case["name"]
            continue
        result = protocol.verify_command(
            KEY, envelope, expected_device_id=DEVICE, nonces=nonces, now=NOW
        )
        assert (result.value if result else "ok") == case["expect"], case["name"]
        seen_ok += result is None
    assert seen_ok == 2


@pytest.mark.parametrize("group", ["acks", "states"])
def test_device_reports_verify(group: str) -> None:
    model: type[Any] = protocol.AckMessage if group == "acks" else protocol.StateReport
    for case in VECTORS[group]:
        report = protocol.parse_report(model, case["expected"])
        assert report is not None
        assert protocol.verify_report(KEY, report, expected_device_id=DEVICE, now=NOW) is None
        assert protocol.canonical_json(report.model_dump(mode="json")).decode() == case["expected"]
