"""Ed25519 and keyed HMAC command signing, key rings and sealing (unit level)."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from visionpilot_core import ota
from visionpilot_core.devices import command_keys as ck
from visionpilot_core.devices import protocol

KEY = bytes(range(32))
DEVICE = "dev_unit00001"
NOW = datetime(2027, 1, 1, tzinfo=UTC)


def _command(**kw):  # noqa: ANN003, ANN202
    return protocol.build_command(
        KEY,
        device_id=DEVICE,
        command_id=kw.pop("command_id", "cmd-unit-0001"),
        state=True,
        duration_s=5,
        now=NOW,
        nonce=kw.pop("nonce", "nonce-unit-0001"),
        **kw,
    )


def test_legacy_command_has_no_alg_or_kid_on_the_wire() -> None:
    wire = json.loads(_command().model_dump_json())
    assert "alg" not in wire and "kid" not in wire
    assert protocol.signature_valid(KEY, _command())


def test_alg_and_kid_are_inside_the_signed_bytes() -> None:
    seed, public = ck.generate_ed25519()
    envelope = _command(kid="ed1", ed25519_seed=seed)
    assert (envelope.alg, envelope.kid) == ("ed25519", "ed1")
    keys = ck.VerifierKeys(ed25519=[ck.Ed25519Key("ed1", public)], require_ed25519=True)
    assert protocol.verify_command(keys, envelope, expected_device_id=DEVICE, now=NOW) is None
    swapped = envelope.model_copy(update={"kid": "ed2"})
    keys.ed25519.append(ck.Ed25519Key("ed2", ck.generate_ed25519()[1]))
    assert (
        protocol.verify_command(keys, swapped, expected_device_id=DEVICE, now=NOW)
        is protocol.Rejection.BAD_SIGNATURE
    )


def test_ed25519_verify_never_raises_on_garbage() -> None:
    _, public = ck.generate_ed25519()
    for sig in ("", "zz", "00" * 64, "ff" * 64, "0" * 127):
        assert ck.ed25519_verify(public, b"message", sig) is False
    assert ck.ed25519_verify(b"short", b"message", "00" * 64) is False


def test_downgrade_and_unknown_key_are_distinct_rejections() -> None:
    seed, public = ck.generate_ed25519()
    keys = ck.VerifierKeys(
        hmac=[ck.HmacKey(None, KEY)], ed25519=[ck.Ed25519Key("ed1", public)], require_ed25519=True
    )
    verdict = protocol.verify_command(keys, _command(), expected_device_id=DEVICE, now=NOW)
    assert verdict is protocol.Rejection.DOWNGRADE
    other = _command(kid="ed9", ed25519_seed=seed, command_id="cmd-unit-0002", nonce="nonce-0002x")
    verdict = protocol.verify_command(keys, other, expected_device_id=DEVICE, now=NOW)
    assert verdict is protocol.Rejection.UNKNOWN_KEY


def test_parse_command_refuses_explicit_null_alg() -> None:
    wire = json.loads(_command().model_dump_json())
    wire["alg"] = None
    assert protocol.parse_command(wire) is None


def test_seal_round_trip_and_binding() -> None:
    new = bytes([7]) * 32
    sealed = ck.seal_key(KEY, "nonce-a", "k2", new)
    assert sealed != new.hex()
    assert ck.unseal_key(KEY, "nonce-a", "k2", sealed) == new
    assert ck.unseal_key(KEY, "nonce-b", "k2", sealed) != new
    assert ck.unseal_key(KEY, "nonce-a", "k3", sealed) != new
    assert ck.unseal_key(bytes(32), "nonce-a", "k2", sealed) != new
    assert ck.unseal_key(KEY, "nonce-a", "k2", "abcd") is None
    with pytest.raises(ValueError):
        ck.seal_key(KEY, "n", "k", b"short")


def test_key_ring_keeps_two_keys_and_retires_on_use() -> None:
    ring = ck.DeviceKeyRing(hmac=[ck.HmacKey(None, KEY)])
    assert ring.add_hmac("k2", bytes([2]) * 32)
    assert ring.add_hmac("k2", bytes([2]) * 32)  # a retry is not an error
    assert not ring.add_hmac("k2", bytes([3]) * 32)  # same id, different key
    assert not ring.add_hmac("bad id", bytes([4]) * 32)
    assert ring.add_hmac("k3", bytes([5]) * 32)
    assert [k.kid for k in ring.hmac] == ["k2", "k3"]  # oldest pushed out
    ring.note_verified(ck.UsedKey(ck.ALG_HMAC, "k2"))  # not the newest: nothing retires
    assert len(ring.hmac) == 2
    ring.note_verified(ck.UsedKey(ck.ALG_HMAC, "k3"))
    assert [k.kid for k in ring.hmac] == ["k3"]


def test_installing_an_ed25519_key_sets_require_for_good() -> None:
    ring = ck.DeviceKeyRing(hmac=[ck.HmacKey(None, KEY)])
    assert not ring.require_ed25519
    assert ring.add_ed25519("ed1", ck.generate_ed25519()[1])
    assert ring.require_ed25519
    ring.note_verified(ck.UsedKey(ck.ALG_ED25519, "ed1"))
    assert ring.require_ed25519


def test_report_candidates_select_by_key_id() -> None:
    keys = [ck.HmacKey(None, b"a" * 32), ck.HmacKey("k2", b"b" * 32)]
    assert protocol.report_candidates(keys, None) == [b"a" * 32, b"b" * 32]
    assert protocol.report_candidates(keys, "k2") == [b"b" * 32]
    assert protocol.report_candidates(keys, "k9") == []


def test_report_kid_is_left_out_of_the_wire_while_absent() -> None:
    legacy = protocol.build_state_report(KEY, device_id=DEVICE, relay_on=True, now=NOW)
    assert "kid" not in json.loads(legacy.model_dump_json())
    named = protocol.build_state_report(KEY, device_id=DEVICE, relay_on=True, now=NOW, kid="k2")
    assert json.loads(named.model_dump_json())["kid"] == "k2"
    assert named.signature != legacy.signature


def test_ota_manifest_round_trip() -> None:
    seed = bytes([9]) * 32
    manifest = ota.OtaManifest(version_code=3, size=10, sha256="ab" * 32, kid="ota1")
    text, signature = ota.sign_manifest(seed, manifest)
    keys = {"ota1": ck.public_from_seed(seed)}
    context = ota.OtaContext(idle_and_safe=True, current_version_code=2)
    decision, parsed = ota.evaluate_ota(text, signature, keys, context)
    assert decision is ota.OtaDecision.ACCEPT and parsed is not None
    assert ota.image_matches(parsed, "AB" * 32) and not ota.image_matches(parsed, "cd" * 32)
    assert ota.evaluate_ota(text, "00" * 64, keys, context)[0] is ota.OtaDecision.BAD_SIGNATURE
