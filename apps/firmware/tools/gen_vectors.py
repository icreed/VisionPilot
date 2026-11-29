"""Generate the cross-check vectors shared by the firmware and the platform.

The platform protocol (packages/core) is the source of truth. Run through ``make
firmware-vectors`` to rewrite both committed copies. Output is deterministic: fixed key, fixed
clock, fixed nonces.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from visionpilot_core import ota
from visionpilot_core.devices import command_keys as ck
from visionpilot_core.devices import protocol

ROOT = Path(__file__).resolve().parents[3]
TARGETS = (
    ROOT / "apps" / "firmware" / "test" / "vectors.json",
    ROOT / "packages" / "core" / "tests" / "firmware_vectors.json",
)

KEY_HEX = "00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff"
DEVICE = "dev_fixture0001"
OTHER_DEVICE = "dev_fixture0002"
NOW = 1_800_000_000
NOW_DT = datetime.fromtimestamp(NOW, UTC)

# Fixed Ed25519 platform keys for the vectors. The seeds are test fixtures, never real keys.
ED_SEEDS = {"ed1": bytes([0x42] * 32), "ed2": bytes([0x43] * 32), "ed9": bytes([0x44] * 32)}
OTA_SEED = bytes([0x45] * 32)
OTA_PUB = ck.public_from_seed(OTA_SEED)
ED_PUBS = {kid: ck.public_from_seed(seed) for kid, seed in ED_SEEDS.items()}
K2_HEX = "ffeeddccbbaa99887766554433221100ffeeddccbbaa99887766554433221100"

#: RFC 8032 section 7.1 test vectors (message hex, public key, signature).
RFC8032 = [
    (
        "",
        "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a",
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b",
    ),
    (
        "72",
        "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c",
        "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00",
    ),
]

CANONICAL_INPUTS = [
    '{"b":1,"a":2}',
    '{ "z" : [1, 2, {"y": null, "x": true}], "a": "text" }',
    '{"s":"quote \\" backslash \\\\ tab \\t nl \\n ctl \\u0001 del \\u007f"}',
    '{"u":"caf\\u00e9 \\u20ac \\ud83d\\ude80 raw é €"}',
    '{"n":[-5,0,123456789012345]}',
    '{"é":1,"e":2,"z":3,"Z":4}',
    "{}",
]


def _command(*, command_id: str, nonce: str, state: bool, duration: int | None, **kw: object):
    now = kw.pop("now", NOW_DT)
    return protocol.build_command(
        bytes.fromhex(KEY_HEX),
        device_id=str(kw.pop("device_id", DEVICE)),
        command_id=command_id,
        state=state,
        duration_s=duration,
        now=now,  # type: ignore[arg-type]
        nonce=nonce,
    )


def _ring(
    *, hmac: list[tuple[str, str]], ed: list[str] | None = None, require: bool = False
) -> dict[str, Any]:
    return {
        "hmac": [{"kid": kid, "key_hex": key} for kid, key in hmac],
        "ed25519": [{"kid": kid, "public_hex": ED_PUBS[kid].hex()} for kid in ed or []],
        "require_ed25519": require,
    }


def _signed(
    *,
    n: int,
    ed: str | None = None,
    hmac_kid: str | None = None,
    key_hex: str = KEY_HEX,
    state: bool = True,
    now: datetime = NOW_DT,
    action: str | None = None,
    params: dict[str, Any] | None = None,
) -> protocol.CommandEnvelope:
    """One command for the keyed vectors. ``n`` makes command id and nonce unique."""
    kw: dict[str, Any] = {
        "device_id": DEVICE,
        "command_id": f"cmd-key-{n:04d}",
        "ttl_seconds": 30,
        "now": now,
        "nonce": f"nonce-key-{n:04d}",
    }
    key = bytes.fromhex(key_hex)
    seed = ED_SEEDS[ed] if ed else None
    kid = ed or hmac_kid
    if action == protocol.ACTION_KEY_ROTATE:
        assert params is not None
        issued = int(now.timestamp())
        raw = protocol.CommandEnvelope(
            device_id=DEVICE,
            command_id=str(kw["command_id"]),
            nonce=str(kw["nonce"]),
            issued_at=issued,
            expires_at=issued + 30,
            action=action,
            params=params,  # unvalidated on purpose: some vectors carry bad parameters
        )
        return protocol._sign_envelope(raw, key=key, kid=kid, ed25519_seed=seed)
    return protocol.build_command(
        key, state=state, duration_s=30 if state else None, kid=kid, ed25519_seed=seed, **kw
    )


def _ed25519_vectors() -> list[dict[str, Any]]:
    cases = [
        {
            "name": f"RFC 8032 test {i + 1}",
            "message_hex": m,
            "public_hex": pk,
            "signature_hex": sig,
            "valid": True,
        }
        for i, (m, pk, sig) in enumerate(RFC8032)
    ]
    seed = ED_SEEDS["ed1"]
    pub = ED_PUBS["ed1"].hex()
    message = bytes(range(256)) * 2
    sig = ck.ed25519_sign(seed, message)
    cases.append(
        {
            "name": "512 byte message, fixed seed",
            "message_hex": message.hex(),
            "public_hex": pub,
            "signature_hex": sig,
            "valid": True,
        }
    )
    flipped = bytearray(message)
    flipped[100] ^= 1
    cases.append(
        {
            "name": "one bit changed in the message",
            "message_hex": bytes(flipped).hex(),
            "public_hex": pub,
            "signature_hex": sig,
            "valid": False,
        }
    )
    bad_sig = bytearray(bytes.fromhex(sig))
    bad_sig[5] ^= 0x80
    cases.append(
        {
            "name": "one bit changed in R",
            "message_hex": message.hex(),
            "public_hex": pub,
            "signature_hex": bytes(bad_sig).hex(),
            "valid": False,
        }
    )
    cases.append(
        {
            "name": "wrong public key",
            "message_hex": message.hex(),
            "public_hex": ED_PUBS["ed2"].hex(),
            "signature_hex": sig,
            "valid": False,
        }
    )
    # S + L is the same point equation but not canonical: RFC 8032 requires rejecting it.
    order = 2**252 + 27742317777372353535851937790883648493
    s_int = int.from_bytes(bytes.fromhex(sig)[32:], "little")
    malleable = bytes.fromhex(sig)[:32] + (s_int + order).to_bytes(32, "little")
    cases.append(
        {
            "name": "S + L (non canonical scalar)",
            "message_hex": message.hex(),
            "public_hex": pub,
            "signature_hex": malleable.hex(),
            "valid": False,
        }
    )
    cases.append(
        {
            "name": "public key is not a curve point",
            "message_hex": message.hex(),
            "public_hex": "02" + "00" * 31,
            "signature_hex": sig,
            "valid": False,
        }
    )
    return cases


def _keyed_commands() -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []

    def add(
        name: str,
        ring: dict[str, Any],
        message: str,
        expect: str,
        second: str | None = None,
        action: str = "relay.set",
    ) -> None:
        case: dict[str, Any] = {"name": name, "ring": ring, "message": message, "expect": expect}
        if second is not None:
            case["second"] = second
        if expect == "ok":
            case["action"] = action
        cases.append(case)

    ed_only = _ring(hmac=[("", KEY_HEX)], ed=["ed1"], require=True)
    ed_migrating = _ring(hmac=[("", KEY_HEX)], ed=["ed1"], require=False)
    ed_two = _ring(hmac=[("", KEY_HEX)], ed=["ed1", "ed2"], require=True)
    hmac_two = _ring(hmac=[("", KEY_HEX), ("k2", K2_HEX)])
    hmac_new_only = _ring(hmac=[("k2", K2_HEX)])

    add("ed25519 command", ed_only, _signed(n=1, ed="ed1").model_dump_json(), "ok")
    add(
        "ed25519 exact replay",
        ed_only,
        _signed(n=2, ed="ed1").model_dump_json(),
        "ok",
        second="replay",
    )
    add(
        "ed25519 expired",
        ed_only,
        _signed(n=3, ed="ed1", now=datetime.fromtimestamp(NOW - 100, UTC)).model_dump_json(),
        "expired",
    )
    add(
        "ed25519 issued far in the future",
        ed_only,
        _signed(n=4, ed="ed1", now=datetime.fromtimestamp(NOW + 1000, UTC)).model_dump_json(),
        "not_yet_valid",
    )
    add("ed25519 wrong key id", ed_only, _signed(n=5, ed="ed9").model_dump_json(), "unknown_key")
    tampered = json.loads(_signed(n=6, ed="ed1").model_dump_json())
    tampered["params"]["duration_s"] = 3000
    add("ed25519 tampered params", ed_only, json.dumps(tampered), "bad_signature")
    swapped = json.loads(_signed(n=7, ed="ed1").model_dump_json())
    swapped["kid"] = "ed2"
    add("ed25519 key id swapped to another held key", ed_two, json.dumps(swapped), "bad_signature")
    bad_alg = json.loads(_signed(n=8, ed="ed1").model_dump_json())
    bad_alg["alg"] = "rsa"
    add("unknown algorithm", ed_only, json.dumps(bad_alg), "malformed")
    only_kid = json.loads(_signed(n=9, ed="ed1").model_dump_json())
    del only_kid["alg"]
    add("key id without algorithm", ed_only, json.dumps(only_kid), "malformed")
    null_alg = json.loads(_signed(n=10, ed="ed1").model_dump_json())
    null_alg["alg"] = None
    null_alg["kid"] = None
    add("null algorithm and key id", ed_only, json.dumps(null_alg), "malformed")
    add(
        "ed25519 for another device",
        ed_only,
        protocol.build_command(
            b"",
            device_id=OTHER_DEVICE,
            command_id="cmd-key-0011",
            state=True,
            duration_s=5,
            now=NOW_DT,
            nonce="nonce-key-0011",
            kid="ed1",
            ed25519_seed=ED_SEEDS["ed1"],
        ).model_dump_json(),
        "wrong_device",
    )
    add(
        "ed25519 command with no Ed25519 key installed",
        _ring(hmac=[("", KEY_HEX)]),
        _signed(n=12, ed="ed1").model_dump_json(),
        "unknown_key",
    )

    add(
        "downgrade: legacy HMAC where Ed25519 is required",
        ed_only,
        _signed(n=13).model_dump_json(),
        "downgrade",
    )
    add(
        "downgrade: HMAC with key id where Ed25519 is required",
        ed_only,
        _signed(n=14, hmac_kid="k2", key_hex=K2_HEX).model_dump_json(),
        "downgrade",
    )
    stripped = json.loads(_signed(n=15, ed="ed1").model_dump_json())
    del stripped["alg"]
    del stripped["kid"]
    add(
        "downgrade: alg and kid stripped from an Ed25519 command",
        ed_only,
        json.dumps(stripped),
        "downgrade",
    )
    add(
        "migration: legacy HMAC still accepted before Ed25519 is required",
        ed_migrating,
        _signed(n=16).model_dump_json(),
        "ok",
    )
    add(
        "migration: Ed25519 accepted next to HMAC",
        ed_migrating,
        _signed(n=17, ed="ed1").model_dump_json(),
        "ok",
    )

    add(
        "HMAC with key id",
        hmac_two,
        _signed(n=18, hmac_kid="k2", key_hex=K2_HEX).model_dump_json(),
        "ok",
    )
    add("HMAC legacy while two keys held", hmac_two, _signed(n=19).model_dump_json(), "ok")
    add(
        "HMAC unknown key id",
        hmac_two,
        _signed(n=20, hmac_kid="k3", key_hex=K2_HEX).model_dump_json(),
        "unknown_key",
    )
    add(
        "HMAC key id with the wrong key",
        hmac_two,
        _signed(n=21, hmac_kid="k2", key_hex=KEY_HEX).model_dump_json(),
        "bad_signature",
    )
    add("HMAC legacy key retired", hmac_new_only, _signed(n=22).model_dump_json(), "bad_signature")

    rotate_hmac = {
        "alg": "hmac-sha256",
        "kid": "k2",
        "key": ck.seal_key(bytes.fromhex(KEY_HEX), "nonce-key-0023", "k2", bytes.fromhex(K2_HEX)),
        "skid": "",
    }
    add(
        "key.rotate command",
        _ring(hmac=[("", KEY_HEX)]),
        _signed(n=23, action="key.rotate", params=rotate_hmac).model_dump_json(),
        "ok",
        action="key.rotate",
    )
    add(
        "key.rotate with a non hex key",
        _ring(hmac=[("", KEY_HEX)]),
        _signed(
            n=24, action="key.rotate", params={**rotate_hmac, "key": "zz" * 32}
        ).model_dump_json(),
        "bad_params",
    )
    add(
        "key.rotate with an extra parameter",
        _ring(hmac=[("", KEY_HEX)]),
        _signed(n=25, action="key.rotate", params={**rotate_hmac, "extra": 1}).model_dump_json(),
        "bad_params",
    )
    return cases


def _rotation_flows() -> list[dict[str, Any]]:
    """Sequences run through ``process_command``: install a key, overlap, retire."""
    flows: list[dict[str, Any]] = []

    def state_of(hmac: list[str], ed: list[str], require: bool) -> dict[str, Any]:
        return {"hmac_kids": hmac, "ed25519_kids": ed, "require_ed25519": require}

    def step(message: str, expect: str, after: dict[str, Any]) -> dict[str, Any]:
        return {"message": message, "expect": expect, "after": after}

    k2 = bytes.fromhex(K2_HEX)

    def hmac_rotate(
        n: int, sealing_key_hex: str, skid: str, sign_kid: str | None, sign_key_hex: str
    ) -> protocol.CommandEnvelope:
        nonce = f"nonce-flw-{n:04d}"
        return protocol.build_rotate_command(
            bytes.fromhex(sign_key_hex),
            device_id=DEVICE,
            command_id=f"cmd-flw-{n:04d}",
            params=protocol.RotateParams(
                alg="hmac-sha256",
                kid="k2",
                key=ck.seal_key(bytes.fromhex(sealing_key_hex), nonce, "k2", k2),
                skid=skid,
            ),
            now=NOW_DT,
            nonce=nonce,
            kid=sign_kid,
        )

    def relay(
        n: int, hmac_kid: str | None = None, key_hex: str = KEY_HEX, ed: str | None = None
    ) -> str:
        return protocol.build_command(
            bytes.fromhex(key_hex),
            device_id=DEVICE,
            command_id=f"cmd-flw-{n:04d}",
            state=True,
            duration_s=5,
            now=NOW_DT,
            nonce=f"nonce-flw-{n:04d}",
            kid=ed or hmac_kid,
            ed25519_seed=ED_SEEDS[ed] if ed else None,
        ).model_dump_json()

    flows.append(
        {
            "name": "HMAC key rotation with overlap",
            "initial": _ring(hmac=[("", KEY_HEX)]),
            "steps": [
                step(
                    hmac_rotate(1, KEY_HEX, "", None, KEY_HEX).model_dump_json(),
                    "ok",
                    state_of(["", "k2"], [], False),
                ),
                step(relay(2), "ok", state_of(["", "k2"], [], False)),
                step(relay(3, "k2", K2_HEX), "ok", state_of(["k2"], [], False)),
                step(relay(4), "bad_signature", state_of(["k2"], [], False)),
                step(relay(5, "k2", K2_HEX), "ok", state_of(["k2"], [], False)),
            ],
        }
    )
    flows.append(
        {
            "name": "rotate retry with the same key is idempotent",
            "initial": _ring(hmac=[("", KEY_HEX)]),
            "steps": [
                step(
                    hmac_rotate(6, KEY_HEX, "", None, KEY_HEX).model_dump_json(),
                    "ok",
                    state_of(["", "k2"], [], False),
                ),
                step(
                    hmac_rotate(7, KEY_HEX, "", None, KEY_HEX).model_dump_json(),
                    "ok",
                    state_of(["", "k2"], [], False),
                ),
            ],
        }
    )
    flows.append(
        {
            "name": "rotate sealed under a key the device does not hold is refused",
            "initial": _ring(hmac=[("", KEY_HEX)]),
            "steps": [
                step(
                    hmac_rotate(8, K2_HEX, "k9", None, KEY_HEX).model_dump_json(),
                    "bad_params",
                    state_of([""], [], False),
                ),
            ],
        }
    )
    flows.append(
        {
            "name": "rotate signed with a wrong key does not install anything",
            "initial": _ring(hmac=[("", KEY_HEX)]),
            "steps": [
                step(
                    hmac_rotate(9, KEY_HEX, "", None, K2_HEX).model_dump_json(),
                    "bad_signature",
                    state_of([""], [], False),
                ),
            ],
        }
    )
    ed2_params = {"alg": "ed25519", "kid": "ed1", "key": ED_PUBS["ed1"].hex(), "skid": ""}
    ed_rot = _signed(n=30, action="key.rotate", params=ed2_params)
    ed_next = {"alg": "ed25519", "kid": "ed2", "key": ED_PUBS["ed2"].hex(), "skid": ""}
    flows.append(
        {
            "name": "Ed25519 key installed over the HMAC channel, then rotated, then HMAC refused",
            "initial": _ring(hmac=[("", KEY_HEX)]),
            "steps": [
                step(ed_rot.model_dump_json(), "ok", state_of([""], ["ed1"], True)),
                step(relay(31), "downgrade", state_of([""], ["ed1"], True)),
                step(
                    _signed(n=32, ed="ed1", action="key.rotate", params=ed_next).model_dump_json(),
                    "ok",
                    state_of([""], ["ed1", "ed2"], True),
                ),
                step(relay(33, ed="ed1"), "ok", state_of([""], ["ed1", "ed2"], True)),
                step(relay(34, ed="ed2"), "ok", state_of([""], ["ed2"], True)),
                step(relay(35, ed="ed1"), "unknown_key", state_of([""], ["ed2"], True)),
            ],
        }
    )
    return flows


def _seal_vectors() -> list[dict[str, Any]]:
    out = []
    for i, (cur, new, kid) in enumerate([(KEY_HEX, K2_HEX, "k2"), (K2_HEX, KEY_HEX, "key-7.b")]):
        nonce = f"nonce-seal-{i:04d}"
        out.append(
            {
                "current_key_hex": cur,
                "nonce": nonce,
                "kid": kid,
                "new_key_hex": new,
                "sealed_hex": ck.seal_key(bytes.fromhex(cur), nonce, kid, bytes.fromhex(new)),
            }
        )
    return out


def _ota_vectors() -> list[dict[str, Any]]:
    """Signed manifests and the decision a device with a given state makes."""
    image_hash = "ab" * 32
    keys = [{"kid": "ota1", "public_hex": OTA_PUB.hex()}]
    base_ctx: dict[str, Any] = {
        "halted": False,
        "idle_and_safe": True,
        "current_version_code": 4,
        "max_image_size": 2_000_000,
        "rollback_counter": 1,
        "blocked_version_code": 0,
        "device_id": DEVICE,
    }
    cases: list[dict[str, Any]] = []

    def manifest(**kw: Any) -> ota.OtaManifest:
        fields: dict[str, Any] = {
            "version_code": 5,
            "size": 1_000_000,
            "sha256": image_hash,
            "kid": "ota1",
            "rollback_counter": 2,
        }
        fields.update(kw)
        return ota.OtaManifest(**fields)

    def add(
        name: str,
        m: ota.OtaManifest,
        expect: str,
        *,
        ctx: dict[str, Any] | None = None,
        text: str | None = None,
        signature: str | None = None,
    ) -> None:
        signed_text, sig = ota.sign_manifest(OTA_SEED, m)
        cases.append(
            {
                "name": name,
                "manifest": text if text is not None else signed_text,
                "signature": signature if signature is not None else sig,
                "keys": keys,
                "ctx": {**base_ctx, **(ctx or {})},
                "expect": expect,
            }
        )

    add("valid signed manifest", manifest(), "accept")
    add("halted by kill.ota", manifest(), "halted", ctx={"halted": True})
    add("device busy", manifest(), "not_idle", ctx={"idle_and_safe": False})
    good_text, good_sig = ota.sign_manifest(OTA_SEED, manifest())
    add(
        "tampered size",
        manifest(),
        "bad_signature",
        text=good_text.replace("1000000", "1000001"),
        signature=good_sig,
    )
    add(
        "signature from another key",
        manifest(),
        "bad_signature",
        signature=ck.ed25519_sign(ED_SEEDS["ed1"], good_text.encode()),
    )
    add("unknown key id", manifest(kid="ota9"), "bad_signature")
    add("same version again", manifest(version_code=4), "rollback")
    add("older version", manifest(version_code=3), "rollback")
    add("anti rollback counter lower than the device's", manifest(rollback_counter=0), "rollback")
    add(
        "version blocked after a failed boot",
        manifest(),
        "blocked",
        ctx={"blocked_version_code": 5},
    )
    add("needs an intermediate build first", manifest(min_version_code=5), "below_min_version")
    add("outside the staged rollout share", manifest(rollout_pct=0), "not_in_rollout")
    add("inside the staged rollout share", manifest(rollout_pct=100), "accept")
    add("image larger than the partition", manifest(), "too_large", ctx={"max_image_size": 500_000})
    add(
        "signed but not a manifest",
        manifest(),
        "bad_manifest",
        text='{"size":1}',
        signature=ck.ed25519_sign(OTA_SEED, b'{"size":1}'),
    )
    buckets = [ota.rollout_bucket(DEVICE, 5), ota.rollout_bucket(OTHER_DEVICE, 5)]
    low, high = sorted(buckets)
    pct = low + 1
    add(
        "rollout share includes this device's bucket",
        manifest(rollout_pct=pct),
        "accept",
        ctx={"device_id": DEVICE if buckets[0] == low else OTHER_DEVICE},
    )
    if high >= pct:
        add(
            "rollout share excludes this device's bucket",
            manifest(rollout_pct=pct),
            "not_in_rollout",
            ctx={"device_id": OTHER_DEVICE if buckets[1] == high else DEVICE},
        )
    return cases


def build() -> dict:
    key = bytes.fromhex(KEY_HEX)
    commands: list[dict] = []

    def add(name: str, message: str, expect: str) -> None:
        commands.append({"name": name, "message": message, "expect": expect})

    on = _command(command_id="cmd-on-0001", nonce="nonce-0001", state=True, duration=30)
    add("valid on", on.model_dump_json(), "ok")
    off = _command(command_id="cmd-off-0001", nonce="nonce-0002", state=False, duration=None)
    add("valid off", off.model_dump_json(), "ok")
    add("exact replay of the first command", on.model_dump_json(), "replay")

    tampered = json.loads(on.model_dump_json())
    tampered["nonce"] = "nonce-0003"
    tampered["params"]["duration_s"] = 3000
    add("tampered duration keeps old signature", json.dumps(tampered), "bad_signature")

    unsigned = json.loads(on.model_dump_json())
    unsigned["nonce"] = "nonce-0004"
    unsigned["signature"] = ""
    add("empty signature", json.dumps(unsigned), "bad_signature")

    expired = _command(
        command_id="cmd-exp-0001",
        nonce="nonce-0005",
        state=True,
        duration=5,
        now=datetime.fromtimestamp(NOW - 100, UTC),
    )
    add("expired", expired.model_dump_json(), "expired")

    future = _command(
        command_id="cmd-fut-0001",
        nonce="nonce-0006",
        state=True,
        duration=5,
        now=datetime.fromtimestamp(NOW + 1000, UTC),
    )
    add("issued far in the future", future.model_dump_json(), "not_yet_valid")

    other = _command(
        command_id="cmd-oth-0001",
        nonce="nonce-0007",
        state=True,
        duration=5,
        device_id=OTHER_DEVICE,
    )
    add("addressed to another device", other.model_dump_json(), "wrong_device")

    unknown = protocol.sign_message(
        key,
        protocol.CommandEnvelope(
            device_id=DEVICE,
            command_id="cmd-unk-0001",
            nonce="nonce-0008",
            issued_at=NOW,
            expires_at=NOW + 30,
            action="relay.explode",
            params={"state": True, "duration_s": 5},
        ),
    )
    add("unknown action", unknown.model_dump_json(), "unknown_action")

    bad_params = protocol.sign_message(
        key,
        protocol.CommandEnvelope(
            device_id=DEVICE,
            command_id="cmd-bad-0001",
            nonce="nonce-0009",
            issued_at=NOW,
            expires_at=NOW + 30,
            action="relay.set",
            params={"state": True, "duration_s": 0},
        ),
    )
    add("duration out of range", bad_params.model_dump_json(), "bad_params")

    add("not json", "{nope", "malformed")
    short_id = json.loads(on.model_dump_json())
    short_id["command_id"] = "short"
    short_id["nonce"] = "nonce-0010"
    add("command id too short", json.dumps(short_id), "malformed")
    extra = json.loads(on.model_dump_json())
    extra["nonce"] = "nonce-0011"
    extra["extra"] = 1
    add("unexpected field", json.dumps(extra), "malformed")

    acks = []
    ack_cases: tuple[dict[str, Any], ...] = (
        {"command_id": "cmd-on-0001", "accepted": True, "state": True, "reason": None},
        {
            "command_id": "cmd-on-0002",
            "accepted": False,
            "state": False,
            "reason": "rate_limit_minute",
        },
        {"command_id": "cmd-on-0003", "accepted": False, "state": None, "reason": 'bad "reason" é'},
        {"command_id": "cmd-on-0004", "accepted": True, "state": True, "reason": None, "kid": "k2"},
    )
    for kwargs in ack_cases:
        ack = protocol.build_ack(key, device_id=DEVICE, now=NOW_DT, **kwargs)
        acks.append(
            {
                "input": {**kwargs, "device_id": DEVICE, "ts": NOW},
                "expected": protocol.canonical_json(ack.model_dump(mode="json")).decode(),
            }
        )

    states = []
    state_cases: tuple[dict[str, Any], ...] = (
        {
            "relay_on": True,
            "online": True,
            "firmware_version": "0.1.0",
            "uptime_s": 3600,
            "rssi": -61,
            "override": False,
        },
        {
            "relay_on": False,
            "online": True,
            "firmware_version": "0.1.0",
            "uptime_s": 0,
            "rssi": None,
            "override": True,
        },
        {
            "relay_on": False,
            "online": True,
            "firmware_version": None,
            "uptime_s": None,
            "rssi": None,
            "override": False,
        },
        {
            "relay_on": True,
            "online": True,
            "firmware_version": "0.2.0",
            "uptime_s": 12,
            "rssi": -70,
            "override": False,
            "sensors": [
                {"name": "Front door", "kind": "CONTACT", "active": True},
                {"name": "Hall.1", "kind": "MOTION", "active": False},
                {"name": "Kitchen_smoke-2", "kind": "SMOKE", "active": False},
            ],
        },
        {
            "relay_on": True,
            "online": True,
            "firmware_version": "0.3.0",
            "uptime_s": 99,
            "rssi": -55,
            "override": True,
            "safety_timers": {
                "on_remaining_s": 42,
                "override_remaining_s": 300,
                "link_silent_s": 7,
            },
        },
        {
            "relay_on": False,
            "online": True,
            "firmware_version": "0.4.0",
            "uptime_s": 5,
            "rssi": -60,
            "override": False,
            "kid": "k2",
        },
    )
    for kwargs in state_cases:
        report = protocol.build_state_report(key, device_id=DEVICE, now=NOW_DT, **kwargs)
        states.append(
            {
                "input": {**kwargs, "device_id": DEVICE, "ts": NOW},
                "expected": protocol.canonical_json(report.model_dump(mode="json")).decode(),
            }
        )

    return {
        "description": "Generated by apps/firmware/tools/gen_vectors.py. Do not edit.",
        "key_hex": KEY_HEX,
        "device_id": DEVICE,
        "now": NOW,
        "canonical": [
            {"input": text, "expected": protocol.canonical_json(json.loads(text)).decode()}
            for text in CANONICAL_INPUTS
        ],
        "commands": commands,
        "ed25519": _ed25519_vectors(),
        "keyed_commands": _keyed_commands(),
        "rotation_flows": _rotation_flows(),
        "seals": _seal_vectors(),
        "ota": _ota_vectors(),
        "acks": acks,
        "states": states,
    }


def render() -> str:
    return json.dumps(build(), indent=2, ensure_ascii=False) + "\n"


def main() -> int:
    text = render()
    for target in TARGETS:
        target.write_text(text, encoding="utf-8")
        print(f"wrote {target.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
