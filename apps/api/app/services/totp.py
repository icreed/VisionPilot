"""RFC 6238 TOTP (SHA-1, 6 digits, 30 second step) and recovery codes.

Implemented with the standard library: the algorithm is small and a dependency would add attack
surface for no gain. Codes are compared in constant time. The caller stores the last accepted
step and passes it back, so one code cannot be used twice inside its validity window.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote

STEP_SECONDS = 30
DIGITS = 6
#: Accept the previous and next step to tolerate clock drift between phone and server.
WINDOW = 1
RECOVERY_CODE_COUNT = 10


def generate_secret() -> str:
    """160-bit random secret, base32 without padding (the form authenticator apps expect)."""
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _hotp(secret: str, counter: int) -> str:
    padded = secret + "=" * (-len(secret) % 8)
    key = base64.b32decode(padded, casefold=True)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(value % 10**DIGITS).zfill(DIGITS)


def code_at(secret: str, at: float | None = None) -> str:
    return _hotp(secret, int((time.time() if at is None else at) // STEP_SECONDS))


def verify(
    secret: str, code: str, *, last_step: int | None = None, at: float | None = None
) -> int | None:
    """Return the matching time step, or ``None``. A step at or before ``last_step`` is a replay."""
    candidate = code.strip().replace(" ", "")
    if len(candidate) != DIGITS or not candidate.isdigit():
        return None
    now_step = int((time.time() if at is None else at) // STEP_SECONDS)
    matched: int | None = None
    # Check every step in the window so timing does not reveal which one matched.
    for step in range(now_step - WINDOW, now_step + WINDOW + 1):
        if hmac.compare_digest(_hotp(secret, step), candidate) and matched is None:
            matched = step
    if matched is None or (last_step is not None and matched <= last_step):
        return None
    return matched


def otpauth_uri(secret: str, account: str, issuer: str) -> str:
    label = quote(f"{issuer}:{account}", safe="")
    return (
        f"otpauth://totp/{label}?secret={secret}&issuer={quote(issuer, safe='')}"
        f"&algorithm=SHA1&digits={DIGITS}&period={STEP_SECONDS}"
    )


def generate_recovery_codes(count: int = RECOVERY_CODE_COUNT) -> list[str]:
    """80-bit codes shown once as ``xxxxx-xxxxx-xxxxx-xxxxx``."""
    codes = []
    for _ in range(count):
        raw = secrets.token_hex(10)
        codes.append("-".join(raw[i : i + 5] for i in range(0, 20, 5)))
    return codes


def normalise_recovery_code(code: str) -> str:
    return code.strip().lower().replace("-", "").replace(" ", "")


def hash_recovery_code(code: str) -> str:
    """SHA-256 is adequate here: the codes carry 80 bits of entropy, so there is nothing to
    brute-force, unlike a human-chosen password."""
    return hashlib.sha256(normalise_recovery_code(code).encode()).hexdigest()
