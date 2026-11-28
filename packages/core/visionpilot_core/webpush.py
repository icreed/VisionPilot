"""Web Push message encryption (RFC 8291, aes128gcm) and VAPID authorisation (RFC 8292).

Built on ``cryptography``, which the core already depends on, so no push SDK is needed. The
module is pure: it builds the request headers and the encrypted body, and the caller sends them
through the SSRF-guarded sender, because a push endpoint is a URL a client handed us.

Verified here against the RFC 8291 appendix A vector and a decrypt round trip. Delivery to a real
push service (FCM, Mozilla, Apple) has not been exercised.

Generate a VAPID key pair with ``python -m visionpilot_core.webpush``.
"""

from __future__ import annotations

import base64
import json
import os
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

RECORD_SIZE = 4096
#: One record only. The payload cap is the record size minus the 86 byte header, the 16 byte
#: tag and one padding byte. Alerts are far smaller, so multi-record bodies are not needed.
MAX_PLAINTEXT = RECORD_SIZE - 86 - 16 - 1
VAPID_TTL_SECONDS = 12 * 3600


class WebPushError(ValueError):
    pass


def b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def b64url_decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _public_bytes(key: ec.EllipticCurvePublicKey) -> bytes:
    return key.public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )


def _load_public(raw: bytes) -> ec.EllipticCurvePublicKey:
    try:
        return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), raw)
    except ValueError as exc:
        raise WebPushError("invalid subscription public key") from exc


def encrypt_payload(
    plaintext: bytes,
    p256dh: str,
    auth: str,
    *,
    server_key: ec.EllipticCurvePrivateKey | None = None,
    salt: bytes | None = None,
) -> bytes:
    """Encrypt ``plaintext`` for one subscription. ``server_key`` and ``salt`` are for tests."""
    if len(plaintext) > MAX_PLAINTEXT:
        raise WebPushError("payload too large")
    try:
        ua_public_raw = b64url_decode(p256dh)
        auth_secret = b64url_decode(auth)
    except Exception as exc:  # noqa: BLE001
        raise WebPushError("subscription keys are not base64url") from exc
    if len(auth_secret) != 16:
        raise WebPushError("auth secret must be 16 bytes")
    ua_public = _load_public(ua_public_raw)

    server_key = server_key or ec.generate_private_key(ec.SECP256R1())
    server_public_raw = _public_bytes(server_key.public_key())
    salt = salt or os.urandom(16)

    shared = server_key.exchange(ec.ECDH(), ua_public)
    prk = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=auth_secret,
        info=b"WebPush: info\x00" + ua_public_raw + server_public_raw,
    ).derive(shared)
    cek = HKDF(
        algorithm=hashes.SHA256(), length=16, salt=salt, info=b"Content-Encoding: aes128gcm\x00"
    ).derive(prk)
    nonce = HKDF(
        algorithm=hashes.SHA256(), length=12, salt=salt, info=b"Content-Encoding: nonce\x00"
    ).derive(prk)

    # 0x02 marks the final record.
    sealed = AESGCM(cek).encrypt(nonce, plaintext + b"\x02", None)
    header = salt + RECORD_SIZE.to_bytes(4, "big") + bytes([len(server_public_raw)])
    return header + server_public_raw + sealed


def decrypt_payload(body: bytes, ua_private: ec.EllipticCurvePrivateKey, auth: str) -> bytes:
    """Receiver side, used by tests to prove the round trip."""
    salt = body[:16]
    idlen = body[20]
    server_public_raw = body[21 : 21 + idlen]
    sealed = body[21 + idlen :]
    ua_public_raw = _public_bytes(ua_private.public_key())
    shared = ua_private.exchange(ec.ECDH(), _load_public(server_public_raw))
    prk = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=b64url_decode(auth),
        info=b"WebPush: info\x00" + ua_public_raw + server_public_raw,
    ).derive(shared)
    cek = HKDF(
        algorithm=hashes.SHA256(), length=16, salt=salt, info=b"Content-Encoding: aes128gcm\x00"
    ).derive(prk)
    nonce = HKDF(
        algorithm=hashes.SHA256(), length=12, salt=salt, info=b"Content-Encoding: nonce\x00"
    ).derive(prk)
    plain = AESGCM(cek).decrypt(nonce, sealed, None)
    return plain.rstrip(b"\x00")[:-1] if plain.endswith(b"\x02") else plain


# ---------------------------------------------------------------- VAPID


@dataclass(frozen=True, slots=True)
class VapidKeys:
    private_key: ec.EllipticCurvePrivateKey

    @property
    def public_b64(self) -> str:
        return b64url_encode(_public_bytes(self.private_key.public_key()))

    @classmethod
    def from_private_b64(cls, value: str) -> VapidKeys:
        """``value`` is the raw 32 byte private scalar, base64url."""
        try:
            scalar = int.from_bytes(b64url_decode(value), "big")
            return cls(ec.derive_private_key(scalar, ec.SECP256R1()))
        except Exception as exc:  # noqa: BLE001
            raise WebPushError("VAPID_PRIVATE_KEY is not a valid P-256 scalar") from exc

    @classmethod
    def generate(cls) -> VapidKeys:
        return cls(ec.generate_private_key(ec.SECP256R1()))

    @property
    def private_b64(self) -> str:
        number = self.private_key.private_numbers().private_value
        return b64url_encode(number.to_bytes(32, "big"))


def vapid_authorization(
    keys: VapidKeys, endpoint: str, subject: str, *, now: float | None = None
) -> str:
    """The ``Authorization`` header value for one push endpoint."""
    parts = urlsplit(endpoint)
    audience = f"{parts.scheme}://{parts.netloc}"
    claims = {
        "aud": audience,
        "exp": int(now if now is not None else time.time()) + VAPID_TTL_SECONDS,
        "sub": subject,
    }
    header = b64url_encode(
        json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode()
    )
    payload = b64url_encode(json.dumps(claims, separators=(",", ":")).encode())
    signing_input = f"{header}.{payload}".encode()
    der = keys.private_key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    signature = b64url_encode(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    return f"vapid t={header}.{payload}.{signature}, k={keys.public_b64}"


def build_push_request(
    *,
    endpoint: str,
    p256dh: str,
    auth: str,
    message: dict[str, str],
    keys: VapidKeys,
    subject: str,
    ttl_seconds: int = 3600,
    urgency: str = "high",
) -> tuple[dict[str, str], bytes]:
    """Headers and body for POSTing ``message`` to a subscription endpoint."""
    body = encrypt_payload(json.dumps(message, separators=(",", ":")).encode(), p256dh, auth)
    headers = {
        "Authorization": vapid_authorization(keys, endpoint, subject),
        "Content-Encoding": "aes128gcm",
        "Content-Type": "application/octet-stream",
        "TTL": str(ttl_seconds),
        "Urgency": urgency,
    }
    return headers, body


if __name__ == "__main__":  # pragma: no cover - operator helper
    generated = VapidKeys.generate()
    print(f"VAPID_PRIVATE_KEY={generated.private_b64}")
    print(f"VAPID_PUBLIC_KEY={generated.public_b64}")
