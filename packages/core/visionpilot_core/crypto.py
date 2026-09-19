"""Credential encryption, hashing, and token generation.

An RTSP URL usually carries inline credentials (``rtsp://admin:pw@host/stream``). Those
are keys to a live view inside someone's premises, so they are encrypted with AES-256-GCM
and never leave the service layer — the API returns only ``redacted_url``.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from urllib.parse import urlparse, urlunparse

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

#: 96-bit nonce, the GCM standard.
IV_BYTES = 12
KEY_BYTES = 32


class SecretDecryptionError(Exception):
    """A stored secret could not be read back.

    Raised for every unreadable-ciphertext case: malformed payload, non-hex bytes, and a
    failed GCM authentication tag (which in practice means a rotated or mismatched key).

    This exists so callers do not have to import from ``cryptography`` to handle a failure,
    and do not have to catch bare ``Exception``. It deliberately does not distinguish
    *why* decryption failed: the distinction is not actionable for a caller, and reporting
    "bad tag" vs "bad padding" back to a client is the classic padding-oracle mistake.
    """


class KeyConfigurationError(RuntimeError):
    """The service's encryption key is missing or malformed.

    Separate from :class:`SecretDecryptionError` because this is an operator
    misconfiguration affecting every secret, not a problem with one stored value.
    Subclasses ``RuntimeError`` so existing startup handling still catches it.
    """


def _load_key(key_hex: str | None = None) -> bytes:
    raw = key_hex if key_hex is not None else os.getenv("CREDENTIAL_ENCRYPTION_KEY")
    if not raw:
        raise KeyConfigurationError(
            "CREDENTIAL_ENCRYPTION_KEY is not set. Generate one with: "
            'python -c "import secrets; print(secrets.token_hex(32))"'
        )
    try:
        key = bytes.fromhex(raw)
    except ValueError as exc:
        raise KeyConfigurationError("CREDENTIAL_ENCRYPTION_KEY must be hexadecimal") from exc
    if len(key) != KEY_BYTES:
        raise KeyConfigurationError(
            f"CREDENTIAL_ENCRYPTION_KEY must be {KEY_BYTES} bytes (64 hex chars); got {len(key)}"
        )
    return key


def encrypt_secret(plaintext: str, key_hex: str | None = None) -> str:
    """Return ``hex(iv):hex(ciphertext_with_tag)``.

    AESGCM appends the authentication tag to the ciphertext, so tampering is detected on
    decrypt rather than silently producing garbage.
    """
    key = _load_key(key_hex)
    iv = os.urandom(IV_BYTES)
    sealed = AESGCM(key).encrypt(iv, plaintext.encode("utf-8"), None)
    return f"{iv.hex()}:{sealed.hex()}"


def decrypt_secret(payload: str, key_hex: str | None = None) -> str:
    """Reverse :func:`encrypt_secret`.

    Raises :class:`SecretDecryptionError` for any unreadable ciphertext and
    :class:`KeyConfigurationError` if the service key itself is unusable.
    """
    key = _load_key(key_hex)
    parts = payload.split(":")
    if len(parts) != 2:
        raise SecretDecryptionError("Malformed encrypted payload (expected iv:ciphertext)")
    iv_hex, sealed_hex = parts
    try:
        plaintext = AESGCM(key).decrypt(bytes.fromhex(iv_hex), bytes.fromhex(sealed_hex), None)
    except (ValueError, InvalidTag) as exc:
        # ValueError covers non-hex input; InvalidTag is a failed authentication tag, which
        # means either tampering or the wrong key. Both are "cannot read this secret".
        raise SecretDecryptionError("Stored secret could not be decrypted") from exc
    try:
        return plaintext.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SecretDecryptionError("Decrypted secret is not valid UTF-8") from exc


def redact_stream_url(url: str) -> str:
    """Strip userinfo for display.

    ``rtsp://admin:hunter2@10.0.0.5:554/h264`` -> ``rtsp://10.0.0.5:554/h264``

    Falls back to a generic placeholder if the URL cannot be parsed but clearly contains
    userinfo, so a password can never leak through a parser edge case — some NVRs emit
    non-standard RTSP paths.
    """
    try:
        parsed = urlparse(url)
        if parsed.hostname is None:
            raise ValueError("no host")
        netloc = parsed.hostname
        if parsed.port:
            netloc = f"{netloc}:{parsed.port}"
        return urlunparse(parsed._replace(netloc=netloc))
    except ValueError:
        return "<hidden stream url>" if "@" in url else url


def sha256_hex(value: str) -> str:
    """Used for API keys and refresh tokens. Never for passwords — those use bcrypt."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def safe_compare(a: str, b: str) -> bool:
    """Constant-time comparison, to avoid leaking a digest a byte at a time."""
    return hmac.compare_digest(a, b)


def generate_api_key() -> tuple[str, str, str]:
    """Opaque connector credential.

    Returns ``(token, prefix, hash)``. Only the hash is stored; the prefix is shown in
    the UI so a key can be identified without revealing it.
    """
    prefix = secrets.token_hex(4)
    secret = secrets.token_urlsafe(24)
    token = f"vp_{prefix}_{secret}"
    return token, prefix, sha256_hex(token)


def generate_refresh_token() -> str:
    """Opaque, not a JWT.

    Refresh tokens need server-side revocation, which a stateless signed token cannot
    provide.
    """
    return secrets.token_urlsafe(48)
