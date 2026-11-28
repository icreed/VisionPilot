"""The committed firmware vectors still verify with the protocol.

``apps/firmware/test/vectors.json`` is what the C++ host tests run; this copy lives next to the
protocol so a protocol change that breaks the firmware fails here first. Regenerate both with
``make firmware-vectors``.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from visionpilot_core.devices import protocol

PATH = Path(__file__).parent / "firmware_vectors.json"
VECTORS = json.loads(PATH.read_text(encoding="utf-8"))
KEY = bytes.fromhex(VECTORS["key_hex"])
NOW = datetime.fromtimestamp(VECTORS["now"], UTC)


def test_canonical_vectors() -> None:
    for case in VECTORS["canonical"]:
        assert protocol.canonical_json(json.loads(case["input"])).decode() == case["expected"]


def test_command_vectors() -> None:
    nonces = protocol.NonceWindow()
    for case in VECTORS["commands"]:
        envelope = protocol.parse_command(case["message"])
        if envelope is None:
            assert case["expect"] == "malformed", case["name"]
            continue
        result = protocol.verify_command(
            KEY, envelope, expected_device_id=VECTORS["device_id"], nonces=nonces, now=NOW
        )
        assert (result.value if result else "ok") == case["expect"], case["name"]


def test_report_vectors_carry_valid_signatures() -> None:
    for case in VECTORS["acks"]:
        ack = protocol.parse_report(protocol.AckMessage, case["expected"])
        assert ack is not None and protocol.signature_valid(KEY, ack)
    for case in VECTORS["states"]:
        report = protocol.parse_report(protocol.StateReport, case["expected"])
        assert report is not None and protocol.signature_valid(KEY, report)
