# 01 Device platform

Phase 1. Depends on the flag service and pagination from 00-cross-cutting (X-04 to X-07). Sources: ROADMAP.md phase 1, HARDWARE.md, SECURITY.md (signed commands, MQTT, OTA, provisioning).

- [x] **P1-01** Device registry. Source: HARDWARE.md, Provisioning.
  - Accept: device model extended with org, kind, tier, transport, safe state, firmware version and status (`pending`, `active`, `offline`, `revoked`). CRUD routes with keyset pagination, org scoped, flag gated.
- [x] **P1-02** Provisioning claim and per-device credentials. Source: SECURITY.md, MQTT security.
  - Accept: cloud issues one broker credential per device (client cert preferred), registers device `pending`, activates on first signed heartbeat.
  - Accept: revoking a device removes credential and ACL and disconnects it.
  - Status: partial. Per-device password and signing key issued once through a one-time claim token, device activates on first signed heartbeat, revoke wipes credentials and fails commands, and `make mosquitto-config` drops revoked devices from the broker files. Closed in close-gaps round 2 (tested with fakes on SQLite, not against a real broker): per-device client certificates behind `feature.device_client_certs` (device CA, fingerprint, serial and expiry stored, private key shown once, CRL on revoke and reissue, optional Mosquitto cert listener); live disconnect after revoke or rotate behind `feature.broker_live_disconnect` through a `BrokerControl` interface (command based, fake in tests, retried until confirmed); broker sync safe with several API replicas (Redis lease, change counter, idempotent output; `feature.broker_sync_lease`). Not verified: a real reload, CRL enforcement, the 8884 listener, a real disconnect command, the Redis lease against real Redis (`docs/VERIFICATION.md`). Claim, rotate and revoke reach the broker through the sync, which needs `MQTT_SYNC_DIR`; without it the operator runs `make mosquitto-config` and reloads. Phase 6 gap task: a new device key reaches the device only through the signed channel (`key.rotate`, behind `feature.device_key_push`): signed with the key the device holds now, a new HMAC key sealed under it, an Ed25519 public key sent as is. The device holds two keys per scheme and retires the old one on the first command signed with the new one; the platform promotes a pushed HMAC key on the first signed report that names it and keeps the old one verifying for 24 hours. Tested end to end with a simulated device, core vectors and firmware host tests. Not run on hardware.
- [x] **P1-03** Signed commands with idempotency and ack. Source: SECURITY.md, Signed device commands.
  - Accept: envelope fields `device_id`, `command_id`, `nonce`, `issued_at`, `expires_at`, `action`, `params`, `signature`. Ed25519 with HMAC-SHA256 fallback, key set with ids.
  - Accept: repeated `command_id` returns the earlier ack. Expired, replayed or badly signed commands are rejected (tests in `packages/core` and cross-tested with firmware logic).
  - Accept: action succeeds only when reported state matches. Timeout is a failure and alerts. Offline devices fail commands instead of queueing.
  - Status: partial. HMAC-SHA256 envelope with expiry, nonce window, idempotent `command_id`, ack with matching state, no queueing for offline devices (`packages/core/visionpilot_core/devices/protocol.py`). Firmware cross-test done: shared vectors (`apps/firmware/test/vectors.json`, `packages/core/tests/firmware_vectors.json`) pass in the C++ host tests and in Python. Closed in round 2 behind `feature.device_command_alerts`: an ack timeout writes a `device.command_timeout` audit entry and sends a push message (tested with a fake notifier). Closed in the phase 6 gap task: Ed25519 command signing with key ids (`alg` and `kid` inside the signed bytes, absent for legacy HMAC so existing signatures are unchanged), behind `feature.device_ed25519`. The API stores a per-device public key and key id (seed AES-GCM encrypted), the verifier accepts both schemes during migration and refuses HMAC where Ed25519 is required (`downgrade`), and unknown or retired key ids are `unknown_key`. The firmware verifier (`apps/firmware/src/protocol/ed25519.cpp`, SHA-512 in `sha512.cpp`, written from RFC 8032 and TweetNaCl's public-domain arithmetic) is host tested against the RFC 8032 vectors and the Python `cryptography` library through the shared vectors. Not run on an ESP32.
- [x] **P1-04** RELAY action handler. Source: HARDWARE.md, Relay architecture; ROADMAP.md.
  - Accept: handler in `HANDLER_LIST`, removed from planned actions, idempotent, tier gated, `ActionResult.retryable` set correctly, duration required and capped.
  - Accept: `kill.relay_commands` flag stops all relay commands.
- [x] **P1-05** On-device safety rules. Source: HARDWARE.md, On-device safety.
  - Accept: max on-time, auto-revert on connectivity loss and reset, manual override with lockout reported in state, per-minute and per-hour actuation limits with rejection reasons, per-device safe state.
  - Accept: logic written host-testable with unit tests.
  - Status: done in `apps/firmware/src/safety/` with unit tests in `apps/firmware/test/test_main.cpp` (`make firmware-test`). Not yet run on hardware.
- [ ] **P1-06** ESP32 firmware in `apps/firmware`. Source: HARDWARE.md, ESP32 and MQTT over TLS.
  - Accept: own README, build and host tests. MQTT over TLS 1.2+ on 8883 with embedded CA, topics `cmd`, `ack`, `state` (retained), `hb`.
  - Accept: 60 second heartbeat with version, uptime, RSSI, relay state, safety timers. Last will `offline`.
  - Note: cannot be compiled in the sandbox, so protocol logic is cross-tested against `packages/core`.
  - Status: partial. Pure modules (protocol, safety, relay polarity, topics, provisioning window, OTA policy) are host tested and cross-tested with shared vectors. Wi-Fi, SNTP, MQTT over TLS with pinned CA, last will, 60 second heartbeat and retained state are written in `src/net/` and `src/main.cpp` but not compiled or run on hardware. The signed state and heartbeat report now carries `safety_timers` (`on_remaining_s`, `override_remaining_s`, `link_silent_s`), cross-tested with shared vectors and accepted by the API; reports without it keep their signature. Phase 6 gap task: key ring with rotation and persistence (`protocol/keyring.cpp`), Ed25519 verification and OTA manifest and state machine logic are host tested; `main.cpp` and provisioning glue use them but are still not compiled or run on hardware, so this stays unticked.
- [ ] **P1-07** Signed OTA. Source: HARDWARE.md, Signed OTA; SECURITY.md, Firmware signing.
  - Accept: Ed25519 signed images and manifests, dual partition with rollback, anti-rollback counter, staged rollout, halt by `kill.ota` flag, update only when idle and safe.
  - Accept: secure boot v2 and flash encryption documented for production units.
  - Status: partial. Acceptance policy (kill flag, idle and safe, anti-rollback counter, size, signature gate, hash match) is host tested in `src/ota/ota_policy.*`. Not done: Ed25519 verifier (default refuses every image), download, dual partition rollback, staged rollout, secure boot docs. Phase 6 gap task: Ed25519 signed manifests (version code, size, sha256, anti-rollback counter, minimum version, rollout share, key id) verified on the device side with the new verifier (`ota_policy.cpp`); dual partition state machine with rollback on failed boot confirmation, boot loops and confirmation timeout (`ota_state.cpp`), all host tested; the default verifier accepts images only when `VP_OTA_PUBKEY` is configured. Cloud side: signed releases, staged rollout, halt, rollback as a new higher release, per-device pin, `kill.ota` honoured (`feature.ota`). Still hardware-only and untested: the download loop, `esp_ota_*` partition switching, secure boot v2 and flash encryption (see docs/HARDWARE.md), so this stays unticked.
- [ ] **P1-08** BLE and temporary AP provisioning, factory reset. Source: HARDWARE.md, Provisioning, Factory reset.
  - Accept: setup code per unit, Wi-Fi credentials never over an unauthenticated channel, AP closes after 10 minutes or on success.
  - Accept: 10 second button hold wipes Wi-Fi, credential and org, restores safe state, re-enters provisioning.
  - Status: partial. Provisioning window (10 minutes, 5 attempts, closes on success) and the 10 second reset hold are host tested. The temporary AP flow and factory reset are written in `src/provisioning/provisioning_ap.cpp` and `main.cpp`, not compiled or run on hardware. BLE: the GATT layout and provisioning framing are in `src/ble/ble_layout.*` (host tested against the shared `test/ble_layout.json`, which a connector test also reads); the NimBLE glue `src/ble/ble_gatt.cpp` is not compiled or run and is not started from `main.cpp`. Web Bluetooth is not done.
- [ ] **P1-09** Self-hosted Mosquitto with TLS and per-device ACLs. Source: HARDWARE.md, MQTT broker choice.
  - Accept: compose service, TLS only, per-device ACL (`cmd` subscribe, `state`/`ack`/`hb` publish, no wildcards), only platform services publish to `cmd`.
  - Accept: documented EMQX migration steps and connection limits.
  - Status: partial. Compose service, TLS-only listener, anonymous off, per-device ACL generated from the registry, connection limits (`infra/mosquitto`). Not exercised against a real broker in the sandbox. EMQX migration steps still to write.
- [ ] **P1-10** MQTT bridge service. Source: SCALABILITY.md, Realtime and MQTT sizing.
  - Accept: consumes `state`, `ack`, `hb` and writes batched updates. State rows updated in place, history only on change.
  - Status: partial. `app/services/mqtt.py` bridge handles `state`, `ack`, `hb`, `lwt`; state updates in place and history is written only on change. Not done: batched writes. Tested with an in-memory transport only.
- [ ] **P1-11** Presence and offline alerts. Source: HARDWARE.md, Heartbeats and last will.
  - Accept: offline after last will or three missed heartbeats, alert raised, pending commands fail.
  - Status: partial. Offline on last will or three missed heartbeats, pending commands fail, `device.offline` audit entry written. Round 2, behind `feature.device_offline_notifications`: a push message goes to the organisation's subscriptions when a device goes offline (tested with a fake notifier; real Web Push delivery unverified). A push failure never undoes the offline state.
- [ ] **P1-12** Shelly integration. Source: HARDWARE.md, Third-party devices.
  - Accept: Gen1 and Gen2+ local HTTP and MQTT through connector or cloud MQTT.
  - Status: partial. Device pages in the web app register third-party devices. Gen2 HTTP adapter behind the SSRF guard (public https addresses only). Not done: Gen1, MQTT.
- [ ] **P1-13** Tasmota integration. Source: HARDWARE.md, Third-party devices.
  - Accept: `cmnd/`, `stat/`, `tele/` topics through broker or connector bridge.
  - Status: partial. HTTP `/cm` adapter with device-side `PulseTime`. Not done: `cmnd/stat/tele` MQTT.
- [ ] **P1-14** Home Assistant and generic webhook devices. Source: HARDWARE.md, Third-party devices.
  - Accept: REST with long-lived token and MQTT discovery. Generic HTTP with templated URL, headers and body behind the SSRF guard.
  - Status: partial. Home Assistant REST with token and generic webhook with templated URL and body, both behind the SSRF guard. Not done: MQTT discovery.
- [-] **P1-15** Matter and Zigbee. Source: ROADMAP.md, HARDWARE.md. Deferred ("later").
  - Accept: tracked, built through the connector or a bridge after phase 3.
- [ ] **P1-16** Third-party trust tier and adapter safety. Source: HARDWARE.md, Third-party devices.
  - Accept: platform-side max on-time and rate limits, explicit target confirmation at setup, lower trust tier shown in UI, tier gates actions and triggers.
  - Accept: mains loads use only certified plugs from the supported list.
  - Status: partial. Platform-side auto-off (retried up to 5 times with backoff while `revert_at` is held as a lease, then an `device.auto_off_failed` audit entry),  explicit target confirmation at registration, `third_party` trust tier and notice in the API. Third-party badge and notice are shown in the web app (typecheck and build only, no UI tests). Round 2, behind `feature.third_party_rate_limits`: per-minute (default 6) and per-hour (default 60) on-command limits per device, overridable with `maxOnPerMinute` and `maxOnPerHour` in the device config, counted from stored commands so they hold across replicas; off commands are never limited. Tested on SQLite only. Left unticked because the web UI and real adapters are unverified.
- [ ] **P1-17** Installer warnings and docs. Source: HARDWARE.md, Relay architecture; COMPLIANCE.md.
  - Accept: app and docs show contact rating (for example 30 V DC, 1 A), fail-open or fail-secure choice for locks, and "not for life-safety" notice.
  - Status: partial. Docs (`apps/firmware/docs/wiring.md`) and web warnings in `device-parts.tsx` show the rating, fail-safe choice and notice. Web side is typechecked and built only, no UI tests, so left unticked.

## Known open gaps in phase 1

These are the not-done parts of the partial items above, collected so none is lost. Each stays open until built and tested.

- Closed in the close-gaps task (tested on SQLite only, not on Postgres, a broker or hardware): automatic broker credential and ACL sync (file regeneration with read-back check and reload command, a real reload is unverified); state report replay record per device (same-second copy still possible); login throttling that third parties cannot use to lock an account, with a step-up hook (Turnstile untested live, no widget in the web form); third-party dispatch no longer holds a DB session during HTTP; auto-off sweep uses `FOR UPDATE SKIP LOCKED` (asserted on the compiled Postgres SQL, not run against Postgres); `requiresConfirmation` defaults to true with an audited opt-out; sources, triggers and deliveries lists return `{items, nextCursor}` (breaking API change).
- Ed25519 envelope signing and key ids (P1-03) are closed in code behind `feature.device_ed25519` and `feature.device_key_push`, with HMAC kept working during the migration. Only the run on an ESP32 is open. The timeout alert is closed (`feature.device_command_alerts`).
- Ed25519 OTA verifier, manifest checks, dual partition state machine, staged rollout and rollback are closed in code and host tests (P1-07). Open and hardware-only: the download loop, partition switching on a real ESP32, secure boot v2 and flash encryption (documented in docs/HARDWARE.md).
- Compiling and running the BLE glue on an ESP32, starting it from `main.cpp`, and Web Bluetooth (P1-08).
- Safety timers in the heartbeat are closed in code (P1-06). No firmware has been compiled for or run on an ESP32.
- EMQX migration steps are written (docs/HARDWARE.md); a real broker run of the Mosquitto config is still open (P1-09).
- Batched writes in the MQTT bridge (P1-10). Tested with an in-memory transport only.
- Owner notification when a device goes offline is closed behind `feature.device_offline_notifications` (P1-11). Real push delivery is unverified.
- Shelly Gen1 and MQTT, Tasmota `cmnd/stat/tele` over MQTT, Home Assistant MQTT discovery (P1-12 to P1-14).
- Third-party rate limits are closed behind `feature.third_party_rate_limits` (P1-16). No UI test.
- No UI tests for the devices pages, third-party notice or installer warnings (P1-16, P1-17). Typecheck and build only.
- PWA not verified in a browser. Service worker shell and offline page only.
