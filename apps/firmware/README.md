# VisionPilot relay firmware

ESP32 firmware for the VisionPilot relay. It switches a **low-voltage dry contact only**. It never switches mains. For anything bigger than the contact rating, the user adds a transistor stage or an extra relay (see [docs/wiring.md](docs/wiring.md)). Not for life-safety functions.

Design: [docs/HARDWARE.md](../../docs/HARDWARE.md) and [docs/SECURITY.md](../../docs/SECURITY.md).

## Layout

| Folder | Purpose | Arduino includes |
| --- | --- | --- |
| `src/protocol/` | SHA-256, HMAC, strict JSON, canonical form, signed command, ack and state messages, nonce window | no |
| `src/safety/` | Max on-time, link-loss fail-safe, rate limits, manual override lockout | no |
| `src/relay/` | Output interface and polarity (`relay.h`), GPIO driver (`relay_gpio.*`) | only `relay_gpio.*` |
| `src/net/` | Topic builder (`topics.*`), Wi-Fi, SNTP and MQTT over TLS (`wifi_mqtt.*`) | only `wifi_mqtt.*` |
| `src/provisioning/` | Provisioning window and reset-button logic (`provisioning.*`), temporary AP (`provisioning_ap.*`) | only `provisioning_ap.*` |
| `src/ota/` | Signed OTA manifest and acceptance policy (`ota_policy.*`), dual partition state machine (`ota_state.*`), verifier hook (`ota_update.*`) | only `ota_update.*` |
| `src/config/` | Pins and limits, NVS storage, embedded CA | only `config_store.*` |
| `src/main.cpp` | Arduino glue | yes |
| `test/` | Host C++ tests and `vectors.json` | no |
| `tests/` | Python cross-check against `packages/core` | no |
| `tools/gen_vectors.py` | Regenerates the vectors from `packages/core` | no |
| `docs/` | Wiring, provisioning, flashing | |

Files without Arduino includes compile with plain `g++`. That is what the host tests use.

## Tests

```sh
make firmware-test      # from the repository root
make firmware-vectors   # after changing packages/core devices/protocol.py
```

`firmware-test` compiles the pure modules with `g++ -std=c++17 -Wall -Wextra -Werror`, runs the unit tests, then runs the Python conformance test. Both sides read the same `test/vectors.json`, which `tools/gen_vectors.py` produces from the platform protocol. The firmware code must reach the same canonical JSON, the same signatures and the same accept or reject decision as the platform for every vector.

## Build and flash

See [docs/flashing.md](docs/flashing.md). The PlatformIO build cannot run in the project's CI sandbox, so **the Arduino glue files (`main.cpp`, `*_gpio`, `wifi_mqtt`, `provisioning_ap`, `config_store`) have not been compiled yet.** Treat the first flash as bring-up.

## Status

Implemented and host tested: signed command verification (HMAC and Ed25519, key ids, downgrade refusal, signature, device, expiry, skew, action, params, replay), key ring with `key.rotate` and overlap, signed ack and state, safety rules, topic building, provisioning window and reset hold, OTA manifest verification and acceptance policy, OTA dual partition state machine.

Written, not compiled or run on hardware: Wi-Fi, SNTP, MQTT over TLS with pinned CA, last will, 60 second heartbeat, retained state, temporary AP provisioning with one-time claim, NVS config, GPIO relay, button handling, factory reset.

BLE: `src/ble/ble_layout.*` holds the GATT layout and chunked provisioning framing, host tested against `test/ble_layout.json` (also read by `apps/connector/tests/test_ble_layout.py`, so either side drifting fails a test). `src/ble/ble_gatt.cpp` is the NimBLE glue (`h2zero/NimBLE-Arduino` in `platformio.ini`); it has not been compiled or run and `main.cpp` does not start it yet. State reports accept a `sensors` list (up to 8, signed like the server); no sensor pins are read yet.

Planned and hardware-only: OTA download loop and partition switching, secure boot v2 and flash encryption (docs/HARDWARE.md), client certificates. Third-party code notice: `THIRD_PARTY.md`.
