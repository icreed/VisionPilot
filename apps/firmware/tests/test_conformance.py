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
from visionpilot_core import ota
from visionpilot_core.devices import command_keys as ck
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


# ------------------------------------------------------------------ Ed25519, key ids, rotation


def _ring(data: dict[str, Any]) -> ck.DeviceKeyRing:
    return ck.DeviceKeyRing(
        hmac=[ck.HmacKey(k["kid"] or None, bytes.fromhex(k["key_hex"])) for k in data["hmac"]],
        ed25519=[ck.Ed25519Key(k["kid"], bytes.fromhex(k["public_hex"])) for k in data["ed25519"]],
        require_ed25519=data["require_ed25519"],
    )


@pytest.mark.parametrize("case", VECTORS["ed25519"], ids=lambda c: c["name"])
def test_ed25519_vectors(case: dict) -> None:
    assert (
        ck.ed25519_verify(
            bytes.fromhex(case["public_hex"]),
            bytes.fromhex(case["message_hex"]),
            case["signature_hex"],
        )
        is case["valid"]
    )


@pytest.mark.parametrize("case", VECTORS["keyed_commands"], ids=lambda c: c["name"])
def test_keyed_command_vectors(case: dict) -> None:
    ring = _ring(case["ring"])
    nonces = protocol.NonceWindow()
    envelope = protocol.parse_command(case["message"])
    if envelope is None:
        assert case["expect"] == "malformed"
        return
    result = protocol.verify_command(
        ring, envelope, expected_device_id=DEVICE, nonces=nonces, now=NOW
    )
    assert (result.value if result else "ok") == case["expect"]
    if "second" in case:
        again = protocol.verify_command(
            ring, envelope, expected_device_id=DEVICE, nonces=nonces, now=NOW
        )
        assert (again.value if again else "ok") == case["second"]
    if case["expect"] == "ok":
        assert envelope.action == case["action"]


@pytest.mark.parametrize("flow", VECTORS["rotation_flows"], ids=lambda f: f["name"])
def test_rotation_flows(flow: dict) -> None:
    ring = _ring(flow["initial"])
    nonces = protocol.NonceWindow()
    for step in flow["steps"]:
        envelope = protocol.parse_command(step["message"])
        assert envelope is not None
        result = protocol.process_command(
            ring, envelope, expected_device_id=DEVICE, nonces=nonces, now=NOW
        )
        assert (result.value if result else "ok") == step["expect"]
        after = step["after"]
        assert [k.kid or "" for k in ring.hmac] == after["hmac_kids"]
        assert [k.kid for k in ring.ed25519] == after["ed25519_kids"]
        assert ring.require_ed25519 is after["require_ed25519"]


def test_seal_vectors() -> None:
    for case in VECTORS["seals"]:
        current = bytes.fromhex(case["current_key_hex"])
        new = bytes.fromhex(case["new_key_hex"])
        assert ck.seal_key(current, case["nonce"], case["kid"], new) == case["sealed_hex"]
        assert ck.unseal_key(current, case["nonce"], case["kid"], case["sealed_hex"]) == new
        # A different nonce or key id gives a different keystream.
        assert ck.unseal_key(current, "other-nonce", case["kid"], case["sealed_hex"]) != new


@pytest.mark.parametrize("case", VECTORS["ota"], ids=lambda c: c["name"])
def test_ota_vectors(case: dict) -> None:
    keys = {k["kid"]: bytes.fromhex(k["public_hex"]) for k in case["keys"]}
    decision, manifest = ota.evaluate_ota(
        case["manifest"], case["signature"], keys, ota.OtaContext(**case["ctx"])
    )
    assert decision.value == case["expect"]
    assert (manifest is not None) == (case["expect"] == "accept")
