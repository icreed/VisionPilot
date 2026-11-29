"""The connector verifies Ed25519 and keyed HMAC commands before forwarding, like the device."""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
from visionpilot_core import connector as proto
from visionpilot_core.devices import command_keys as ck
from visionpilot_core.devices import protocol
from visionpilot_core.devices.protocol import Rejection

from visionpilot_connector.cloud import CloudClient
from visionpilot_connector.commands import CommandForwarder
from visionpilot_connector.config import Credential

KEY_HEX = "33" * 32
KEY = bytes.fromhex(KEY_HEX)
CRED = Credential(connector_id="con_1", signing_key=KEY_HEX, org_id="org_1")
DEVICE = "dev_abc"
DEV_KEY = bytes.fromhex("11" * 32)
NEW_KEY = bytes.fromhex("22" * 32)
NOW = datetime(2027, 1, 1, tzinfo=UTC)


class Sink:
    def __init__(self) -> None:
        self.delivered: list[bytes] = []

    async def deliver(self, device_id: str, payload: bytes) -> None:
        self.delivered.append(payload)


def _command(n: int, **kw):  # noqa: ANN003, ANN202
    return protocol.build_command(
        kw.pop("key", DEV_KEY),
        device_id=DEVICE,
        command_id=f"cmd-conn-{n:04d}",
        state=True,
        duration_s=5,
        now=NOW,
        nonce=f"nonce-conn-{n:04d}",
        **kw,
    ).model_dump_json()


async def test_ed25519_command_is_forwarded_and_hmac_is_a_downgrade() -> None:
    seed, public = ck.generate_ed25519()
    sink = Sink()
    forwarder = CommandForwarder({}, sink)
    forwarder.update_keys(
        {
            DEVICE: ck.VerifierKeys(
                hmac=[ck.HmacKey(None, DEV_KEY)],
                ed25519=[ck.Ed25519Key("ed1", public)],
                require_ed25519=True,
            )
        }
    )
    assert await forwarder.handle(_command(1, kid="ed1", ed25519_seed=seed), now=NOW) is None
    assert await forwarder.handle(_command(2), now=NOW) is Rejection.DOWNGRADE
    assert await forwarder.handle(_command(3, kid="ed9", ed25519_seed=seed), now=NOW) is (
        Rejection.UNKNOWN_KEY
    )
    # An exact replay of the forwarded command is dropped.
    assert await forwarder.handle(_command(1, kid="ed1", ed25519_seed=seed), now=NOW) is (
        Rejection.REPLAY
    )
    assert len(sink.delivered) == 1


async def test_keyed_hmac_during_a_rotation_overlap() -> None:
    sink = Sink()
    forwarder = CommandForwarder({DEVICE: DEV_KEY}, sink)
    forwarder.update_keys(
        {
            DEVICE: ck.VerifierKeys(
                hmac=[ck.HmacKey(None, DEV_KEY), ck.HmacKey("k2", NEW_KEY)],
            )
        }
    )
    assert await forwarder.handle(_command(1), now=NOW) is None
    assert await forwarder.handle(_command(2, key=NEW_KEY, kid="k2"), now=NOW) is None
    assert await forwarder.handle(_command(3, key=DEV_KEY, kid="k2"), now=NOW) is (
        Rejection.BAD_SIGNATURE
    )
    assert len(sink.delivered) == 2


async def test_plain_key_lists_still_work() -> None:
    sink = Sink()
    forwarder = CommandForwarder({}, sink)
    forwarder.update_keys({DEVICE: [DEV_KEY, NEW_KEY]})
    assert await forwarder.handle(_command(1, key=NEW_KEY), now=NOW) is None


async def test_fetch_returns_key_sets_for_devices_with_key_ids() -> None:
    _, public = ck.generate_ed25519()

    def handler(request: httpx.Request) -> httpx.Response:
        req = proto.DeviceKeysRequest.model_validate_json(request.content)
        entry = proto.DeviceKeyEntry(
            device_id=DEVICE,
            version=3,
            wrapped=proto.wrap_device_key(
                KEY, DEV_KEY, connector_id="con_1", device_id=DEVICE, version=3
            ),
            key_id="k2",
            pending_wrapped=proto.wrap_device_key(
                KEY, NEW_KEY, connector_id="con_1", device_id=DEVICE, version=3, slot="pending"
            ),
            pending_key_id="k3",
            command_keys=[proto.CommandKeyEntry(kid="ed1", public_key=public.hex())],
            require_ed25519=True,
        )
        reply = proto.DeviceKeysReply(
            connector_id="con_1", request_ts=req.ts, ts=req.ts, keys=[entry]
        )
        return httpx.Response(200, json=proto.sign_request(KEY, reply).model_dump(mode="json"))

    cloud = CloudClient(
        "https://api", CRED, client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    fetched = await cloud.fetch_device_keys()
    key_set = fetched[DEVICE]
    assert isinstance(key_set, ck.VerifierKeys)
    assert [(k.kid, k.key) for k in key_set.hmac] == [("k2", DEV_KEY), ("k3", NEW_KEY)]
    assert [k.kid for k in key_set.ed25519] == ["ed1"] and key_set.require_ed25519
