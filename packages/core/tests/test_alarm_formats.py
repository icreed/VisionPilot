"""Alarm-monitoring encoders (P6-06). Frames below were computed by hand from the format rules."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from visionpilot_core.alarm_formats import (
    AlarmFormatError,
    contact_id_checksum,
    contact_id_message,
    contact_id_valid,
    crc16_arc,
    sia_dcs_frame,
    sia_dcs_valid,
)


def test_contact_id_known_frame() -> None:
    # 1234 18 1 130 01 001: digits count with 0 as 10, sum = 66, 66 mod 15 = 6, check = 15 - 6.
    assert contact_id_message("1234", "130") == "1234 18 1130 01 001 9"


def test_contact_id_restore_and_zone() -> None:
    # 0001 18 3 601 02 015: 10+10+10+1 + 1+8 + 3+6+10+1 + 10+2 + 10+1+5 = 88, 88 mod 15 = 13.
    assert (
        contact_id_message("0001", "601", qualifier=3, group=2, zone=15) == "0001 18 3601 02 015 2"
    )


def test_contact_id_checksum_is_f_when_sum_is_a_multiple_of_fifteen() -> None:
    # 5559 18 1 140 01 000: 24 + 9 + 1 + 15 + 11 + 30 = 90, a multiple of 15, so the digit is F.
    digits = "5559" + "18" + "1" + "140" + "01" + "000"
    assert sum(10 if c == "0" else int(c) for c in digits) == 90
    assert contact_id_checksum(digits) == "F"
    assert contact_id_message("5559", "140", zone=0) == "5559 18 1140 01 000 F"


def test_contact_id_valid_roundtrip_and_tamper() -> None:
    message = contact_id_message("4321", "140", zone=7)
    assert contact_id_valid(message)
    assert contact_id_valid(message.replace(" ", ""))
    flipped = message[:-1] + ("A" if message[-1] != "A" else "B")
    assert not contact_id_valid(flipped)
    assert not contact_id_valid("1234 19 1130 01 001 9")
    assert not contact_id_valid("short")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"account": "12", "code": "130"},
        {"account": "12A4", "code": "130"},
        {"account": "1234", "code": "13"},
        {"account": "1234", "code": "130", "qualifier": 2},
        {"account": "1234", "code": "130", "group": 100},
        {"account": "1234", "code": "130", "zone": 1000},
    ],
)
def test_contact_id_rejects_bad_input(kwargs: dict) -> None:
    with pytest.raises(AlarmFormatError):
        contact_id_message(**kwargs)


def test_crc16_arc_check_value() -> None:
    # The published check value of CRC-16/ARC.
    assert crc16_arc(b"123456789") == 0xBB3D
    assert crc16_arc(b"") == 0


def test_sia_dcs_known_frame() -> None:
    at = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    frame = sia_dcs_frame("1234", "BA", sequence=3, at=at)
    text = '"SIA-DCS"0003L0#1234[#1234|Nri1/BA1]_03:04:05,01-02-2026'
    payload = f"0{len(text):03X}{text}".encode()
    assert frame == b"\n" + f"{crc16_arc(payload):04X}".encode() + payload + b"\r"
    assert frame == b'\nA40D0038"SIA-DCS"0003L0#1234[#1234|Nri1/BA1]_03:04:05,01-02-2026\r'
    assert sia_dcs_valid(frame)


def test_sia_dcs_receiver_and_no_timestamp() -> None:
    frame = sia_dcs_frame("ABC123", "pa".upper(), sequence=9999, receiver=2, zone=12, area=3)
    assert b'"SIA-DCS"9999R2L0#ABC123[#ABC123|Nri3/PA12]' in frame
    assert b"_" not in frame
    assert sia_dcs_valid(frame)


def test_sia_dcs_detects_corruption() -> None:
    frame = sia_dcs_frame("1234", "UA")
    assert sia_dcs_valid(frame)
    assert not sia_dcs_valid(frame.replace(b"UA", b"UB"))
    assert not sia_dcs_valid(frame[:-1])
    assert not sia_dcs_valid(b"garbage")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"account": "12", "code": "BA"},
        {"account": "12G4", "code": "BA"},
        {"account": "1234", "code": "B"},
        {"account": "1234", "code": "BA", "sequence": 0},
        {"account": "1234", "code": "BA", "zone": 1000},
    ],
)
def test_sia_dcs_rejects_bad_input(kwargs: dict) -> None:
    with pytest.raises(AlarmFormatError):
        sia_dcs_frame(**kwargs)
