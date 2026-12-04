"""Command signing keys: Ed25519 and keyed HMAC, key ids, sealing and the device key ring.

Two signature schemes protect cloud to device commands:

- ``hmac-sha256``: the per-device shared key (the original scheme). A command without ``alg``
  is this scheme with the device's only key. A command with ``alg`` and ``kid`` names which
  key signed it, which is what makes rotation with an overlap possible.
- ``ed25519``: the platform signs with a per-device private key and the device holds only the
  public key, so a stolen device cannot forge commands for itself or anyone else. ``alg`` and
  ``kid`` are inside the signed bytes, so neither can be stripped or swapped.

:class:`DeviceKeyRing` is the Python model of what the firmware keeps in flash (a mirror of
``apps/firmware/src/protocol/keyring.cpp``). Rotation adds a *pending* key next to the current
one. Both verify until the first command arrives that was signed with the new key. That command
proves the platform adopted it, so the older key retires. A device that has been told to use
Ed25519 also refuses HMAC commands from then on (``require_ed25519``), which stops a downgrade.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from dataclasses import dataclass, field

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

ALG_HMAC = "hmac-sha256"
ALG_ED25519 = "ed25519"
ALGORITHMS = (ALG_HMAC, ALG_ED25519)

#: Key ids are short, printable and safe to put in a topic, log line or filename.
KID_PATTERN = re.compile(r"^[A-Za-z0-9_.\-]{1,32}$")
#: A device keeps at most this many keys per scheme: the current one and a pending one.
MAX_SLOTS = 2
SEAL_LABEL = b"vp-key-seal|"


def valid_kid(kid: str) -> bool:
    return bool(KID_PATTERN.match(kid))


# ------------------------------------------------------------------ Ed25519


def generate_ed25519() -> tuple[bytes, bytes]:
    """Return ``(private_seed, public_key)``, 32 bytes each."""
    private = Ed25519PrivateKey.generate()
    return private_seed(private), public_bytes(private.public_key())


def private_seed(private: Ed25519PrivateKey) -> bytes:
    return private.private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    )


def public_bytes(public: Ed25519PublicKey) -> bytes:
    return public.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def public_from_seed(seed: bytes) -> bytes:
    return public_bytes(Ed25519PrivateKey.from_private_bytes(seed).public_key())


def ed25519_sign(seed: bytes, payload: bytes) -> str:
    return Ed25519PrivateKey.from_private_bytes(seed).sign(payload).hex()


def ed25519_verify(public_key: bytes, payload: bytes, signature_hex: str) -> bool:
    """True only for a valid 64 byte signature. Never raises on attacker controlled input."""
    if len(signature_hex) != 128 or len(public_key) != 32:
        return False
    try:
        signature = bytes.fromhex(signature_hex)
        Ed25519PublicKey.from_public_bytes(public_key).verify(signature, payload)
    except (ValueError, InvalidSignature):
        return False
    return True


# ------------------------------------------------------------------ sealing


def _keystream(current_key: bytes, nonce: str, kid: str) -> bytes:
    return hmac.new(
        current_key, SEAL_LABEL + nonce.encode() + b"|" + kid.encode(), hashlib.sha256
    ).digest()


def seal_key(current_key: bytes, nonce: str, kid: str, new_key: bytes) -> str:
    """Hide a new 32 byte HMAC key from anyone who can read the broker topic.

    The keystream is HMAC-SHA256 under the key the device already holds, bound to the command
    nonce and the new key id, so it is never reused. The envelope signature authenticates the
    result (encrypt, then sign). Only the holder of the current key can unseal.
    """
    if len(new_key) != 32:
        raise ValueError("key must be 32 bytes")
    stream = _keystream(current_key, nonce, kid)
    return bytes(a ^ b for a, b in zip(new_key, stream, strict=True)).hex()


def unseal_key(current_key: bytes, nonce: str, kid: str, sealed_hex: str) -> bytes | None:
    try:
        sealed = bytes.fromhex(sealed_hex)
    except ValueError:
        return None
    if len(sealed) != 32:
        return None
    stream = _keystream(current_key, nonce, kid)
    return bytes(a ^ b for a, b in zip(sealed, stream, strict=True))


# ------------------------------------------------------------------ verification keys


@dataclass(frozen=True, slots=True)
class HmacKey:
    #: ``None`` is the legacy key of a device that was claimed before key ids existed.
    kid: str | None
    key: bytes


@dataclass(frozen=True, slots=True)
class Ed25519Key:
    kid: str
    public_key: bytes


@dataclass(slots=True)
class VerifierKeys:
    """Every key a verifier accepts for one device, newest last."""

    hmac: list[HmacKey] = field(default_factory=list)
    ed25519: list[Ed25519Key] = field(default_factory=list)
    #: When true an HMAC command is a downgrade attempt and is refused.
    require_ed25519: bool = False

    @classmethod
    def legacy(cls, key: bytes) -> VerifierKeys:
        return cls(hmac=[HmacKey(None, key)])


@dataclass(frozen=True, slots=True)
class UsedKey:
    alg: str
    kid: str | None


@dataclass(slots=True)
class DeviceKeyRing(VerifierKeys):
    """What a device holds, with the rotation rules. Pure state, no I/O."""

    def current_hmac(self) -> HmacKey | None:
        """The key reports are signed with: the newest one, so the platform sees the switch."""
        return self.hmac[-1] if self.hmac else None

    def unseal_for_rotation(self, nonce: str, kid: str, sealed_hex: str, skid: str) -> bytes | None:
        """Unseal under the key named ``skid`` (empty means the legacy key without an id)."""
        sealing = next((k for k in self.hmac if (k.kid or "") == skid), None)
        if sealing is None:
            return None
        return unseal_key(sealing.key, nonce, kid, sealed_hex)

    def add_hmac(self, kid: str, key: bytes) -> bool:
        """Install a pending key. Re-sending the same kid and key is accepted (a retry)."""
        if not valid_kid(kid) or len(key) != 32:
            return False
        existing = next((k for k in self.hmac if k.kid == kid), None)
        if existing is not None:
            return hmac.compare_digest(existing.key, key)
        self.hmac.append(HmacKey(kid, key))
        del self.hmac[:-MAX_SLOTS]
        return True

    def add_ed25519(self, kid: str, public_key: bytes) -> bool:
        if not valid_kid(kid) or len(public_key) != 32:
            return False
        existing = next((k for k in self.ed25519 if k.kid == kid), None)
        if existing is not None:
            self.require_ed25519 = self.require_ed25519 or existing.public_key == public_key
            return existing.public_key == public_key
        self.ed25519.append(Ed25519Key(kid, public_key))
        del self.ed25519[:-MAX_SLOTS]
        # One way: once the device knows a platform public key it never accepts HMAC commands
        # again, so a downgrade cannot be forced by a captured or leaked shared key.
        self.require_ed25519 = True
        return True

    def note_verified(self, used: UsedKey) -> None:
        """A command verified under ``used``. If it is the newest key, retire the older ones."""
        if used.alg == ALG_HMAC and self.hmac and self.hmac[-1].kid == used.kid:
            del self.hmac[:-1]
        elif used.alg == ALG_ED25519 and self.ed25519 and self.ed25519[-1].kid == used.kid:
            del self.ed25519[:-1]


__all__ = [
    "ALGORITHMS",
    "ALG_ED25519",
    "ALG_HMAC",
    "DeviceKeyRing",
    "Ed25519Key",
    "HmacKey",
    "MAX_SLOTS",
    "UsedKey",
    "VerifierKeys",
    "ed25519_sign",
    "ed25519_verify",
    "generate_ed25519",
    "public_from_seed",
    "seal_key",
    "unseal_key",
    "valid_kid",
]
