"""Wire the credential keyring from settings.

New ciphertexts carry the id in ``CREDENTIAL_ENCRYPTION_KEY_ID``. Retired keys listed in
``CREDENTIAL_ENCRYPTION_RETIRED_KEYS`` (``id:hex,id:hex``) stay readable until
a rotation job has called ``reencrypt_secret`` on every row.
"""

from __future__ import annotations

from visionpilot_core.crypto import KeyConfigurationError, configure_keyring

from ..config import Settings


def parse_retired(raw: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in filter(None, (p.strip() for p in raw.split(","))):
        key_id, sep, key_hex = part.partition(":")
        if not sep or not key_id or not key_hex:
            raise KeyConfigurationError("CREDENTIAL_ENCRYPTION_RETIRED_KEYS must be id:hex pairs")
        out[key_id] = key_hex
    return out


def configure_from_settings(settings: Settings) -> None:
    retired = parse_retired(settings.CREDENTIAL_ENCRYPTION_RETIRED_KEYS)
    if settings.CREDENTIAL_ENCRYPTION_KEY_ID in retired:
        raise KeyConfigurationError("The active key id must not also be listed as retired")
    configure_keyring(settings.CREDENTIAL_ENCRYPTION_KEY_ID, retired)
