"""Generate the cross-check vectors shared by the firmware and the platform.

The platform protocol (packages/core) is the source of truth. Run through ``make
firmware-vectors`` to rewrite both committed copies. Output is deterministic: fixed key, fixed
clock, fixed nonces.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from visionpilot_core.devices import protocol

ROOT = Path(__file__).resolve().parents[3]
TARGETS = (
    ROOT / "apps" / "firmware" / "test" / "vectors.json",
    ROOT / "packages" / "core" / "tests" / "firmware_vectors.json",
)

KEY_HEX = "00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff"
DEVICE = "dev_fixture0001"
OTHER_DEVICE = "dev_fixture0002"
NOW = 1_800_000_000
NOW_DT = datetime.fromtimestamp(NOW, UTC)

CANONICAL_INPUTS = [
    '{"b":1,"a":2}',
    '{ "z" : [1, 2, {"y": null, "x": true}], "a": "text" }',
    '{"s":"quote \\" backslash \\\\ tab \\t nl \\n ctl \\u0001 del \\u007f"}',
    '{"u":"caf\\u00e9 \\u20ac \\ud83d\\ude80 raw é €"}',
    '{"n":[-5,0,123456789012345]}',
    '{"é":1,"e":2,"z":3,"Z":4}',
    "{}",
]


def _command(*, command_id: str, nonce: str, state: bool, duration: int | None, **kw: object):
    now = kw.pop("now", NOW_DT)
    return protocol.build_command(
        bytes.fromhex(KEY_HEX),
        device_id=str(kw.pop("device_id", DEVICE)),
        command_id=command_id,
        state=state,
        duration_s=duration,
        now=now,  # type: ignore[arg-type]
        nonce=nonce,
    )


def build() -> dict:
    key = bytes.fromhex(KEY_HEX)
    commands: list[dict] = []

    def add(name: str, message: str, expect: str) -> None:
        commands.append({"name": name, "message": message, "expect": expect})

    on = _command(command_id="cmd-on-0001", nonce="nonce-0001", state=True, duration=30)
    add("valid on", on.model_dump_json(), "ok")
    off = _command(command_id="cmd-off-0001", nonce="nonce-0002", state=False, duration=None)
    add("valid off", off.model_dump_json(), "ok")
    add("exact replay of the first command", on.model_dump_json(), "replay")

    tampered = json.loads(on.model_dump_json())
    tampered["nonce"] = "nonce-0003"
    tampered["params"]["duration_s"] = 3000
    add("tampered duration keeps old signature", json.dumps(tampered), "bad_signature")

    unsigned = json.loads(on.model_dump_json())
    unsigned["nonce"] = "nonce-0004"
    unsigned["signature"] = ""
    add("empty signature", json.dumps(unsigned), "bad_signature")

    expired = _command(
        command_id="cmd-exp-0001",
        nonce="nonce-0005",
        state=True,
        duration=5,
        now=datetime.fromtimestamp(NOW - 100, UTC),
    )
    add("expired", expired.model_dump_json(), "expired")

    future = _command(
        command_id="cmd-fut-0001",
        nonce="nonce-0006",
        state=True,
        duration=5,
        now=datetime.fromtimestamp(NOW + 1000, UTC),
    )
    add("issued far in the future", future.model_dump_json(), "not_yet_valid")

    other = _command(
        command_id="cmd-oth-0001",
        nonce="nonce-0007",
        state=True,
        duration=5,
        device_id=OTHER_DEVICE,
    )
    add("addressed to another device", other.model_dump_json(), "wrong_device")

    unknown = protocol.sign_message(
        key,
        protocol.CommandEnvelope(
            device_id=DEVICE,
            command_id="cmd-unk-0001",
            nonce="nonce-0008",
            issued_at=NOW,
            expires_at=NOW + 30,
            action="relay.explode",
            params={"state": True, "duration_s": 5},
        ),
    )
    add("unknown action", unknown.model_dump_json(), "unknown_action")

    bad_params = protocol.sign_message(
        key,
        protocol.CommandEnvelope(
            device_id=DEVICE,
            command_id="cmd-bad-0001",
            nonce="nonce-0009",
            issued_at=NOW,
            expires_at=NOW + 30,
            action="relay.set",
            params={"state": True, "duration_s": 0},
        ),
    )
    add("duration out of range", bad_params.model_dump_json(), "bad_params")

    add("not json", "{nope", "malformed")
    short_id = json.loads(on.model_dump_json())
    short_id["command_id"] = "short"
    short_id["nonce"] = "nonce-0010"
    add("command id too short", json.dumps(short_id), "malformed")
    extra = json.loads(on.model_dump_json())
    extra["nonce"] = "nonce-0011"
    extra["extra"] = 1
    add("unexpected field", json.dumps(extra), "malformed")

    acks = []
    ack_cases: tuple[dict[str, Any], ...] = (
        {"command_id": "cmd-on-0001", "accepted": True, "state": True, "reason": None},
        {
            "command_id": "cmd-on-0002",
            "accepted": False,
            "state": False,
            "reason": "rate_limit_minute",
        },
        {"command_id": "cmd-on-0003", "accepted": False, "state": None, "reason": 'bad "reason" é'},
    )
    for kwargs in ack_cases:
        ack = protocol.build_ack(key, device_id=DEVICE, now=NOW_DT, **kwargs)
        acks.append(
            {
                "input": {**kwargs, "device_id": DEVICE, "ts": NOW},
                "expected": protocol.canonical_json(ack.model_dump(mode="json")).decode(),
            }
        )

    states = []
    state_cases: tuple[dict[str, Any], ...] = (
        {
            "relay_on": True,
            "online": True,
            "firmware_version": "0.1.0",
            "uptime_s": 3600,
            "rssi": -61,
            "override": False,
        },
        {
            "relay_on": False,
            "online": True,
            "firmware_version": "0.1.0",
            "uptime_s": 0,
            "rssi": None,
            "override": True,
        },
        {
            "relay_on": False,
            "online": True,
            "firmware_version": None,
            "uptime_s": None,
            "rssi": None,
            "override": False,
        },
        {
            "relay_on": True,
            "online": True,
            "firmware_version": "0.2.0",
            "uptime_s": 12,
            "rssi": -70,
            "override": False,
            "sensors": [
                {"name": "Front door", "kind": "CONTACT", "active": True},
                {"name": "Hall.1", "kind": "MOTION", "active": False},
                {"name": "Kitchen_smoke-2", "kind": "SMOKE", "active": False},
            ],
        },
        {
            "relay_on": True,
            "online": True,
            "firmware_version": "0.3.0",
            "uptime_s": 99,
            "rssi": -55,
            "override": True,
            "safety_timers": {
                "on_remaining_s": 42,
                "override_remaining_s": 300,
                "link_silent_s": 7,
            },
        },
    )
    for kwargs in state_cases:
        report = protocol.build_state_report(key, device_id=DEVICE, now=NOW_DT, **kwargs)
        states.append(
            {
                "input": {**kwargs, "device_id": DEVICE, "ts": NOW},
                "expected": protocol.canonical_json(report.model_dump(mode="json")).decode(),
            }
        )

    return {
        "description": "Generated by apps/firmware/tools/gen_vectors.py. Do not edit.",
        "key_hex": KEY_HEX,
        "device_id": DEVICE,
        "now": NOW,
        "canonical": [
            {"input": text, "expected": protocol.canonical_json(json.loads(text)).decode()}
            for text in CANONICAL_INPUTS
        ],
        "commands": commands,
        "acks": acks,
        "states": states,
    }


def render() -> str:
    return json.dumps(build(), indent=2, ensure_ascii=False) + "\n"


def main() -> int:
    text = render()
    for target in TARGETS:
        target.write_text(text, encoding="utf-8")
        print(f"wrote {target.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
