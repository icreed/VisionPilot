"""The connector's BLE constants must equal the shared layout file the firmware tests also read."""

from __future__ import annotations

import json
from pathlib import Path

from visionpilot_connector import ble

LAYOUT_PATH = Path(__file__).resolve().parents[2] / "firmware" / "test" / "ble_layout.json"
LAYOUT = json.loads(LAYOUT_PATH.read_text(encoding="utf-8"))
STATES = json.loads((LAYOUT_PATH.parent / "vectors.json").read_text(encoding="utf-8"))["states"]


def test_uuids_match_shared_layout() -> None:
    chars = LAYOUT["characteristics"]
    assert ble.SERVICE_UUID == LAYOUT["service"]
    assert ble.SETUP_CODE_CHAR == chars["setup_code"]
    assert ble.PROVISION_CHAR == chars["provision"]
    assert ble.STATUS_CHAR == chars["status"]
    assert ble.REPORT_CHAR == chars["report"]


def test_framing_constants_match_shared_layout() -> None:
    assert ble.STATUS_OK == LAYOUT["status_ok"].encode()
    assert ble.CHUNK == LAYOUT["chunk"]
    assert ble.MAX_REPORT_BYTES == LAYOUT["max_report_bytes"]


def test_chunk_sizes_match_shared_layout() -> None:
    for case in LAYOUT["chunk_sizes"]:
        total = case["total"]
        sizes = [min(ble.CHUNK, total - start) for start in range(0, total, ble.CHUNK)]
        assert sizes == case["sizes"]


def test_firmware_state_reports_parse_in_connector() -> None:
    for case in STATES:
        raw = case["expected"].encode()
        assert len(raw) <= ble.MAX_REPORT_BYTES
        reading = ble.parse_report("AA:BB", raw)
        assert reading is not None
        assert reading.device_id == case["input"]["device_id"]
