"""Pure encoders for alarm-monitoring messages (P6-06). No I/O, no clock, no secrets.

Two wire formats a monitoring service may accept:

* Contact ID (SIA DC-05): ``ACCT 18 QXYZ GG CCC S``. ``ACCT`` is a 4 digit account, ``18`` the
  message type, ``Q`` the qualifier (1 new event, 3 restore, 6 status), ``XYZ`` the event code,
  ``GG`` the group, ``CCC`` the zone and ``S`` a check digit. Every digit counts with its value
  except ``0``, which counts as 10. The check digit makes the total a multiple of 15, so it is
  one hex digit from ``1`` to ``F`` (``F`` when the digits already sum to a multiple of 15).
* SIA DCS (SIA DC-09 framing): ``<LF><crc><0LLL>"SIA-DCS"<seq>[R<rcvr>]L<prefix>#<acct>[...]``
  followed by an optional ``_HH:MM:SS,MM-DD-YYYY`` UTC timestamp and ``<CR>``. ``crc`` is four
  upper-case hex digits of CRC-16/ARC over everything after it up to the carriage return, and
  ``LLL`` is the hex length of the part after ``0LLL`` up to the carriage return.

The platform carries the encoded text inside an HTTPS API webhook to a licensed monitoring
service. It does not open raw TCP or UDP to a receiver. These encoders follow the public format
descriptions and are checked against hand computed frames and the CRC-16/ARC check value. They
have not been exercised against a real receiver.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

#: Contact ID event qualifiers.
QUALIFIER_NEW = 1
QUALIFIER_RESTORE = 3
QUALIFIER_STATUS = 6

#: Event codes this product may send. Verified camera alerts use 140 or 130; 601 is a test.
CID_EVENT_CODES = {
    "general_alarm": "140",
    "burglary": "130",
    "panic": "120",
    "manual_test": "601",
}
#: SIA DCS two letter codes matching the table above.
SIA_EVENT_CODES = {
    "general_alarm": "UA",
    "burglary": "BA",
    "panic": "PA",
    "manual_test": "RX",
}

_CID_ACCOUNT = re.compile(r"^[0-9]{4}$")
_SIA_ACCOUNT = re.compile(r"^[0-9A-F]{3,16}$")
_DIGITS = re.compile(r"^[0-9]+$")


class AlarmFormatError(ValueError):
    pass


def _digit_value(ch: str) -> int:
    value = int(ch, 16)
    return 10 if value == 0 else value


def contact_id_checksum(digits: str) -> str:
    """Check digit for the 15 message digits ``ACCT 18 Q XYZ GG CCC`` (no spaces)."""
    total = sum(_digit_value(ch) for ch in digits)
    return "0123456789ABCDEF"[15 - (total % 15)]


def contact_id_message(
    account: str,
    code: str,
    *,
    qualifier: int = QUALIFIER_NEW,
    group: int = 1,
    zone: int = 1,
) -> str:
    """Return ``"ACCT 18 QXYZ GG CCC S"``."""
    if not _CID_ACCOUNT.match(account):
        raise AlarmFormatError("Contact ID account must be 4 digits")
    if not re.fullmatch(r"[0-9A-F]{3}", code):
        raise AlarmFormatError("Contact ID event code must be 3 hex digits")
    if qualifier not in (QUALIFIER_NEW, QUALIFIER_RESTORE, QUALIFIER_STATUS):
        raise AlarmFormatError("Contact ID qualifier must be 1, 3 or 6")
    if not 0 <= group <= 99:
        raise AlarmFormatError("Contact ID group must be 0 to 99")
    if not 0 <= zone <= 999:
        raise AlarmFormatError("Contact ID zone must be 0 to 999")
    body = f"{account}18{qualifier}{code}{group:02d}{zone:03d}"
    check = contact_id_checksum(body)
    return f"{account} 18 {qualifier}{code} {group:02d} {zone:03d} {check}"


def contact_id_valid(message: str) -> bool:
    """True when ``message`` is a well formed Contact ID string with a correct check digit."""
    compact = message.replace(" ", "")
    if len(compact) != 16 or not re.fullmatch(r"[0-9A-F]{16}", compact):
        return False
    if compact[4:6] != "18":
        return False
    return contact_id_checksum(compact[:15]) == compact[15]


def crc16_arc(data: bytes) -> int:
    """CRC-16/ARC: polynomial 0xA001 (reflected), initial value 0, no final xor."""
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def sia_dcs_frame(
    account: str,
    code: str,
    *,
    sequence: int = 1,
    zone: int = 1,
    area: int = 1,
    receiver: int | None = None,
    line_prefix: int = 0,
    at: datetime | None = None,
) -> bytes:
    """Return a DC-09 frame carrying one SIA DCS new event ``Nri<area>/<code><zone>``."""
    acct = account.upper()
    if not _SIA_ACCOUNT.match(acct):
        raise AlarmFormatError("SIA account must be 3 to 16 hex digits")
    if not re.fullmatch(r"[A-Z]{2}", code):
        raise AlarmFormatError("SIA event code must be two letters")
    if not 1 <= sequence <= 9999:
        raise AlarmFormatError("SIA sequence must be 1 to 9999")
    if not 0 <= zone <= 999 or not 0 <= area <= 99 or not 0 <= line_prefix <= 999999:
        raise AlarmFormatError("SIA zone, area or line prefix out of range")
    rcvr = "" if receiver is None else f"R{receiver:X}"
    data = f"[#{acct}|Nri{area}/{code}{zone}]"
    stamp = ""
    if at is not None:
        moment = at.astimezone(UTC) if at.tzinfo else at.replace(tzinfo=UTC)
        stamp = moment.strftime("_%H:%M:%S,%m-%d-%Y")
    text = f'"SIA-DCS"{sequence:04d}{rcvr}L{line_prefix}#{acct}{data}{stamp}'
    if len(text) > 0xFFF:
        raise AlarmFormatError("SIA frame too long")
    payload = f"0{len(text):03X}{text}".encode("ascii")
    return b"\n" + f"{crc16_arc(payload):04X}".encode("ascii") + payload + b"\r"


def sia_dcs_valid(frame: bytes) -> bool:
    """True when ``frame`` has the DC-09 envelope with a matching CRC and length field."""
    if len(frame) < 10 or not frame.startswith(b"\n") or not frame.endswith(b"\r"):
        return False
    inner = frame[1:-1]
    crc_text, payload = inner[:4], inner[4:]
    if not re.fullmatch(rb"[0-9A-F]{4}", crc_text) or len(payload) < 4:
        return False
    if int(crc_text, 16) != crc16_arc(payload):
        return False
    try:
        declared = int(payload[:4], 16)
    except ValueError:
        return False
    return declared == len(payload) - 4
