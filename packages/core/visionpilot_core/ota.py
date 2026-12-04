"""Signed OTA manifests: build, sign, and the acceptance decision the device makes.

The platform signs the canonical JSON text of the manifest with an Ed25519 OTA key. That key is
separate from the command keys, so leaking a command key cannot ship firmware. The device
verifies the exact text it received, then applies :func:`evaluate_ota`, which mirrors
``evaluate_ota`` in ``apps/firmware/src/ota/ota_policy.cpp`` (shared vectors keep them equal).

Manifest fields: ``version_code`` (build number, strictly increasing), ``size``, ``sha256`` of
the image, and optionally ``kid`` (OTA key id), ``min_version_code`` (device must already run
at least this build), ``rollback_counter`` (security version, never lowered), ``rollout_pct``
(staged rollout share, 0 to 100).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .devices.command_keys import ed25519_sign, ed25519_verify, valid_kid

MAX_U32 = 0xFFFFFFFF
_HEX64 = re.compile(r"^[0-9a-fA-F]{64}$")


class OtaDecision(str, Enum):
    ACCEPT = "accept"
    HALTED = "halted"
    NOT_IDLE = "not_idle"
    BAD_SIGNATURE = "bad_signature"
    BAD_MANIFEST = "bad_manifest"
    ROLLBACK = "rollback"
    TOO_LARGE = "too_large"
    BELOW_MIN_VERSION = "below_min_version"
    NOT_IN_ROLLOUT = "not_in_rollout"
    BLOCKED = "blocked"


class OtaManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version_code: int = Field(ge=1, le=MAX_U32)
    size: int = Field(ge=1, le=MAX_U32)
    sha256: str = Field(pattern=_HEX64.pattern)
    kid: str | None = Field(default=None, min_length=1, max_length=32)
    min_version_code: int | None = Field(default=None, ge=0, le=MAX_U32)
    rollback_counter: int | None = Field(default=None, ge=0, le=MAX_U32)
    rollout_pct: int | None = Field(default=None, ge=0, le=100)


@dataclass(slots=True)
class OtaContext:
    halted: bool = False
    idle_and_safe: bool = False
    current_version_code: int = 0
    max_image_size: int = 0
    rollback_counter: int = 0
    blocked_version_code: int = 0
    device_id: str = ""


class OtaCheck(BaseModel):
    """A device asking what firmware it should run. Signed with the device's HMAC key like
    every other device message, so a stranger cannot probe another device's rollout state."""

    model_config = ConfigDict(extra="forbid")

    device_id: str
    version_code: int = Field(ge=0, le=MAX_U32)
    ts: int
    kid: str | None = Field(default=None, max_length=32)
    signature: str = ""


def canonical_manifest(manifest: OtaManifest) -> str:
    body = manifest.model_dump(mode="json", exclude_none=True)
    body["sha256"] = body["sha256"].lower()
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sign_manifest(seed: bytes, manifest: OtaManifest) -> tuple[str, str]:
    """Return ``(manifest_text, signature_hex)``. The text is what the device must verify."""
    text = canonical_manifest(manifest)
    return text, ed25519_sign(seed, text.encode())


def rollout_bucket(device_id: str, version_code: int) -> int:
    digest = hashlib.sha256(f"{device_id}|{version_code}".encode()).digest()
    return int.from_bytes(digest[:4], "big") % 100


def parse_manifest(text: str) -> OtaManifest | None:
    try:
        data: Any = json.loads(text)
        manifest = OtaManifest.model_validate(data)
    except (ValueError, ValidationError, TypeError):
        return None
    if manifest.kid is not None and not valid_kid(manifest.kid):
        return None
    return manifest


def verify_manifest_signature(
    keys: dict[str, bytes], manifest_text: str, signature_hex: str
) -> bool:
    """``keys`` maps OTA key id to public key. A manifest without ``kid`` is accepted only
    when exactly one key is held."""
    try:
        data = json.loads(manifest_text)
    except ValueError:
        return False
    if not isinstance(data, dict):
        return False
    kid = data.get("kid")
    if kid is not None and not isinstance(kid, str):
        return False
    if kid is None:
        if len(keys) != 1:
            return False
        public = next(iter(keys.values()))
    else:
        if kid not in keys:
            return False
        public = keys[kid]
    return ed25519_verify(public, manifest_text.encode(), signature_hex)


def evaluate_ota(
    manifest_text: str,
    signature_hex: str,
    keys: dict[str, bytes],
    ctx: OtaContext,
) -> tuple[OtaDecision, OtaManifest | None]:
    if ctx.halted:
        return OtaDecision.HALTED, None
    if not ctx.idle_and_safe:
        return OtaDecision.NOT_IDLE, None
    # Signature before parsing details: nothing in an unsigned manifest is trusted.
    if not verify_manifest_signature(keys, manifest_text, signature_hex):
        return OtaDecision.BAD_SIGNATURE, None
    manifest = parse_manifest(manifest_text)
    if manifest is None:
        return OtaDecision.BAD_MANIFEST, None
    if manifest.version_code <= ctx.current_version_code:
        return OtaDecision.ROLLBACK, None
    if (manifest.rollback_counter or 0) < ctx.rollback_counter:
        return OtaDecision.ROLLBACK, None
    if ctx.blocked_version_code and manifest.version_code == ctx.blocked_version_code:
        return OtaDecision.BLOCKED, None
    if (manifest.min_version_code or 0) > ctx.current_version_code:
        return OtaDecision.BELOW_MIN_VERSION, None
    pct = 100 if manifest.rollout_pct is None else manifest.rollout_pct
    if pct < 100 and rollout_bucket(ctx.device_id, manifest.version_code) >= pct:
        return OtaDecision.NOT_IN_ROLLOUT, None
    if ctx.max_image_size and manifest.size > ctx.max_image_size:
        return OtaDecision.TOO_LARGE, None
    return OtaDecision.ACCEPT, manifest


def image_matches(manifest: OtaManifest, image_sha256_hex: str) -> bool:
    return hmac.compare_digest(manifest.sha256.lower(), image_sha256_hex.lower())


__all__ = [
    "OtaContext",
    "OtaCheck",
    "OtaDecision",
    "OtaManifest",
    "canonical_manifest",
    "evaluate_ota",
    "image_matches",
    "parse_manifest",
    "rollout_bucket",
    "sign_manifest",
    "verify_manifest_signature",
]
