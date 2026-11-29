# Hardware and device platform

## Relay architecture

The VisionPilot relay is a **low-voltage, dry-contact device only**. It switches a contact (for example a gate controller input, a siren trigger, a lock release input, a lamp driver on a low-voltage circuit). It never switches mains voltage.

- The output is an isolated dry contact or a low-voltage logic output. Rating is stated on the device and kept low (for example 30 V DC, 1 A).
- A user who needs to drive a higher load adds a transistor or MOSFET stage, or an extra relay or contactor that is rated for the load, wired on the user's side.
- **Mains loads use certified third-party smart plugs** (Shelly, Tasmota-flashed certified plugs, or similar) controlled through the third-party integration, not through our own hardware.
- Reasons: no mains safety certification burden on our hardware (see COMPLIANCE.md), lower shock and fire risk, and simpler enclosure design.
- Documentation and the app warn the installer about ratings, and the product label shows them.

## ESP32 and MQTT over TLS

- Own devices use ESP32 modules (a pre-certified module, see COMPLIANCE.md).
- Firmware lives in its own folder tree, `apps/firmware/`, with its own build, tests and README. Protocol logic (envelope parsing, signature check, nonce window, safety state machine) is written so it can be unit tested on a host and cross-tested against `packages/core`.
- Transport is MQTT over TLS 1.2 or higher on port 8883. The device validates the broker certificate against an embedded CA.
- Topics: `vp/{org}/{device}/cmd` (cloud to device), `vp/{org}/{device}/ack`, `vp/{org}/{device}/state`, `vp/{org}/{device}/hb` (device to cloud).
- QoS 1 for commands and acks. State is retained.

## Provisioning

- **BLE:** the app (PWA through Web Bluetooth where supported, otherwise the connector) connects to the unboxed device, authenticates with the setup code printed on it, and sends Wi-Fi credentials, org binding and the device's credential or CSR exchange.
- **Temporary AP:** if BLE is not available, the device opens a short-lived access point with a unique password. The user joins it and enters Wi-Fi details in a local page. The AP closes after 10 minutes or on success.
- The platform signing public key is stored on the device at provisioning. The cloud issues the per-device broker credential.
- The cloud registers the device as `pending` and activates it only after the first signed heartbeat.

## Heartbeats and last will

- The device publishes a heartbeat every 60 seconds with firmware version, uptime, RSSI, relay state and safety timers.
- The MQTT last will publishes `offline` on an unclean disconnect. A clean connect publishes `online`.
- The cloud also marks a device offline after three missed heartbeats, in case the will is lost.
- Offline devices raise an alert, and pending commands for them fail instead of queueing for later execution, because a stale actuation command is dangerous.

## Signed commands with ack

Envelope fields: `command_id`, `nonce`, `issued_at`, `expires_at`, `action`, `params`, `signature`. Details of the signature and replay protection are in SECURITY.md.

1. Cloud signs and publishes the command with a short expiry (typically 30 seconds).
2. Device verifies signature, expiry, nonce and `command_id`. A repeated `command_id` returns the earlier ack without acting again (idempotent).
3. Device checks local safety rules, acts, and publishes an ack (`accepted`, `rejected` with reason).
4. Device publishes its new state.
5. The cloud treats the action as done only when the reported state matches the request. No state within the timeout means failure and an alert.

## On-device safety

Safety is enforced in firmware, regardless of cloud behaviour:

- **Max on-time:** every "on" command carries or defaults to a duration, capped by a device limit. After it elapses the output goes off.
- **Auto-revert:** on loss of connectivity beyond a threshold, or after a watchdog reset or power cycle, the output returns to its configured safe state (default off).
- **Manual override:** a physical button toggles or forces off, and takes precedence over cloud commands for a lockout period. The override state is reported.
- **Rate limit:** a maximum number of actuations per minute and per hour, to stop chatter and abuse. Excess commands are rejected with a reason.
- Safe state is configured per device. Devices that control egress (a door lock) default to fail-open or fail-secure according to the installer's setting and local code, and the docs say the user must decide.
- The relay is not for life-safety functions.

## Signed OTA

- Firmware images are signed with Ed25519. The device verifies before boot partition switch. See SECURITY.md for secure boot, flash encryption and anti-rollback.
- Dual partition layout with automatic rollback when a new image fails to report healthy within a window.
- Rollouts are staged and can be halted by a kill switch flag. Devices only update when idle, with the output in a safe state.

### Production hardening that only hardware can do

These are required for production units and were not performed or verified in this repository:

- Secure boot v2: generate an RSA-3072 or ECDSA signing key offline, burn the key digest into eFuse, sign the bootloader and every image with it. This is separate from the Ed25519 manifest check, which authorises a release; secure boot makes the chip refuse unsigned flash contents. Burning eFuses is irreversible, so rehearse on a sacrificial board.
- Flash encryption (release mode): protects the NVS key ring and the broker credentials at rest. Without it the signing key, the Wi-Fi password and the key ring are readable from the flash chip.
- Anti-rollback in eFuse (`CONFIG_BOOTLOADER_APP_ANTI_ROLLBACK`): the manifest counter in this repository is checked in software and stored in NVS. The eFuse counter is the hardware-backed version of the same idea.
- App rollback (`CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE`) with `esp_ota_mark_app_valid_cancel_rollback()` called after the cloud has seen a signed heartbeat from the new image. `ota_state.cpp` decides when to call it.
- OTA signing key ceremony: the Ed25519 seed (`OTA_SIGNING_KEY`) lives in a secret store or HSM, with the public key compiled into the firmware as `VP_OTA_PUBKEY` and an id (`VP_OTA_KID`). Plan a second key id for rotation before the first release ships.

## Factory reset

A long press (about 10 seconds) on the reset button clears Wi-Fi, the credential and the bound org, returns the output to its safe state, and re-enters provisioning mode. The cloud revokes the credential when the owner removes the device in the app.

## Third-party devices

Third-party devices are supported alongside our own relay so users with existing hardware, and users who need mains control, are covered.

| Integration | How |
|---|---|
| Shelly | Gen1 and Gen2+ local HTTP and MQTT APIs, through the connector or cloud MQTT |
| Tasmota | MQTT topics (`cmnd/`, `stat/`, `tele/`) through the broker or connector bridge |
| Home Assistant | REST API or webhook with a long-lived token, and MQTT discovery |
| Generic webhooks | HTTP call with templated URL, headers and body, with SSRF protection |
| Matter, Zigbee | later, through the connector or a bridge |

These devices cannot verify our signatures, so the safety model is different. Commands go through an adapter that enforces max on-time and rate limits in the platform, requires explicit user confirmation of the target at setup, and shows a lower trust tier in the UI. Mains loads use only certified products from this list. Devices ask for human confirmation by default (`requiresConfirmation` is true). Turning it off needs an explicit acknowledgement and is audited. The device `tier` field gates which actions and triggers may drive them.

## MQTT broker choice

**Mosquitto first, self-hosted.**

- Open source (EPL/EDL), a single small container, runs in a few dozen MB of RAM. The only cost is a small VM (a few dollars a month at the start), with no per-connection or per-message fees as with managed IoT services.
- Supports TLS, username and password or client certificates, and per-user ACL files or a dynamic-security plugin, which covers per-device ACLs.
- Alternatives considered: managed brokers (AWS IoT Core, HiveMQ Cloud) charge per connection and message, which grows with 150k devices. NanoMQ is lighter but has a smaller ecosystem. EMQX has the best scale but needs more resources and operations skill at the start.
- Limit: Mosquitto is single-threaded with no native clustering, so it suits the early stage and up to a few tens of thousands of connections.
- **EMQX later**, once connection count or availability needs demand it. The protocol is the same MQTT, so device firmware is unchanged. The migration plan is in SCALABILITY.md.

## On-site connector

The connector is software on a small always-on box (mini PC or single-board computer) at the customer site.

- **BLE gateway:** talks to nearby BLE devices (provisioning, BLE sensors and relays) and bridges them to the cloud.
- **Local MQTT gateway:** a local broker or bridge so local devices keep working and reporting during an internet outage, and queue only state (not commands) for the cloud.
- **RTSP relay:** pulls LAN camera streams, applies privacy masking and edge inference, and forwards selected frames or clips. Cameras never need to be exposed to the internet.
- Authenticates to the cloud with its own credential, outbound connections only, no inbound ports.
- Runs the same signature verification for commands it forwards to devices.

Setup: an admin enables `feature.connector`, creates a connector under the connectors API (`POST /api/connectors`) and copies the one-time token. On the site box run `visionpilot-connector claim <token>` once (set `CONNECTOR_API_URL`), then `visionpilot-connector run`. A `CONNECTOR` camera source is created with the connector's id and the LAN RTSP URL. To command a relay through the connector, create the device with `connectorId`, add its signing key to `CONNECTOR_DEVICE_KEYS_FILE` and set `CONNECTOR_LOCAL_MQTT_URL` (extras: `edge`, `mqtt`, `ble`). The web UI lists connectors at `/connectors` when `feature.connector` is on.

## Camera sources other than RTSP

| Source | Use | Limits |
|---|---|---|
| Browser camera (`BROWSER_CAMERA`) | Trials and temporary setups with a spare phone or laptop. WebRTC (WHIP) to MediaMTX, then internal RTSP to ingest. | HTTPS required for `getUserMedia`. iOS Safari and background tabs pause the stream. Wake Lock reduces this but is not 24/7. Battery, heat and bandwidth cost. Quality depends on the phone's connection. Holder consent needed, see COMPLIANCE.md. |
| MJPEG (`HTTP_MJPEG`) and HLS (`HLS`) | Cameras or encoders that expose a public http(s) stream. | No credentials in the URL. Fetches go through the egress proxy (SECURITY.md). Not run against ffmpeg. |
| ONVIF discovery | Lists ONVIF cameras on the API host's network. | Addresses only, no profiles or stream URIs. Not run on a real network. The API host is usually not on the customer's LAN, so for homes and shops use discovery from the connector (planned). |
| RTSP through the connector | Permanent installs. | See On-site connector above. |

Permanent installs should use IP cameras through the connector. A phone is not a substitute for a fixed camera.

## PWA as mobile extension

The web app is a Progressive Web App and is the mobile extension of the main platform, not a separate product.

- Installable, with a manifest and service worker.
- Web Push for alerts (the PUSH action).
- Same API and feature flags as the desktop web app, with layouts for small screens.
- Live view and event review, acknowledge alerts, arming mode switch, and device control with confirmation.
- Web Bluetooth provisioning where the browser supports it. Elsewhere use the temporary AP flow or the connector.
- The service worker does not cache authenticated API data.
- A native wrapper can come later if iOS push or BLE limits make it necessary.

## Phase 6 and hardware

The phase 6 features (feedback learning, drafts, semantic search, evaluation, custom detectors, incidents, alarm forwarding and the admin AI view) run in the cloud API and need no device or firmware change. Physical actions proposed by a natural-language draft still go through the same signed commands, owner confirmation and on-device safety limits as any other trigger action. Nothing here was tested on hardware.

## Implementation status

Updated with the firmware and PWA work. "Host tested" means the pure C++ logic in `apps/firmware` is compiled with `g++` and run by `make firmware-test`, together with a Python cross-check against `packages/core` using shared vectors. Nothing in the sandbox compiles for or runs on an ESP32.

| Area | Status |
| --- | --- |
| Signed command, ack and state protocol (HMAC-SHA256, canonical JSON, expiry, nonce window, idempotent command id) | Implemented in `packages/core` and firmware. Host tested and cross-tested. |
| Ed25519 commands, key ids, downgrade refusal | Verify-only Ed25519 in `apps/firmware/src/protocol/ed25519.cpp` (SHA-512 in `sha512.cpp`), checked against the RFC 8032 vectors and the Python `cryptography` library through shared vectors, including a non-canonical scalar and an off-curve key. Key ring with two slots per scheme, persisted as JSON in NVS (`keyring.cpp`). Host tested. The glue in `main.cpp` and `provisioning_ap.cpp` is not compiled or run on hardware. Constant time is not claimed: the verifier handles public data only, but the field arithmetic is the plain TweetNaCl style and has not been timing tested. Speed on an ESP32 is unmeasured. |
| Key rotation to the device | `key.rotate` over the signed channel with overlap, host tested with shared vectors (HMAC overlap and retire, Ed25519 install, rotate and retire, downgrade after install, bad seal, retry, wrong signer). Not run on hardware. |
| On-device safety (max on-time, link-loss fail-safe, rate limits, manual override lockout, boot in safe state) | Implemented, host tested. Not run on hardware. |
| Relay output | Dry contact GPIO driver written, not compiled. Polarity logic host tested. Wiring notes in `apps/firmware/docs/wiring.md`. |
| MQTT over TLS, CA pinning, last will, 60 second heartbeat, retained state | Written (`apps/firmware/src/net`, `main.cpp`), not compiled or run. Embedded CA must be supplied. |
| Provisioning, temporary AP | Window and reset logic host tested. AP and claim flow written, not compiled or run. |
| Provisioning, BLE and Web Bluetooth | Planned. |
| Factory reset (10 second hold) | Hold logic host tested. Wipe and restart written, not run. |
| Signed OTA | Host tested: Ed25519 signed manifest verification, anti-rollback counter, minimum version, staged rollout bucket, size check, kill flag, idle check, and the dual partition state machine (`ota_state.cpp`) with rollback after a failed boot, a boot loop, a confirmation timeout or a power cut during download. The device accepts images only when an OTA public key is compiled in (`-DVP_OTA_PUBKEY=...`); without one every image is refused. Cloud side (`feature.ota`) is tested with fakes. Hardware-only and not built or run: the download loop, `esp_ota_*` partition switching and boot confirmation, secure boot v2 and flash encryption. |
| Third-party devices | Shelly Gen2, Tasmota HTTP, Home Assistant REST and generic webhook through the API. Gen1, MQTT variants and Matter or Zigbee are planned. |
| Web devices pages | List with cursor pagination, add wizard with one-time claim token, detail with state and command history, test command with confirmation, third-party registration. Behind `feature.devices`. Typecheck and build only, no UI tests. |
| Relay action in trigger builder | Device picker, behind `feature.relay_actions`. |
| PWA | Manifest, icons, service worker (shell and offline page only, no API caching) and registration are in. Push is a stub with no subscription. Not verified in a browser. |
| On-site connector package (`apps/connector`) | Built behind `feature.connector`. Claim (one-time token, key shown once), signed heartbeat with signed reply, list with cursor pagination, revoke, audit. Tested on SQLite with a mock HTTP transport. Not run on a mini PC and not run in the container (no Docker here). |
| Connector command channel | The connector polls a signed endpoint (outbound only). The cloud queues the device-signed envelope in `connector_commands` for devices created with a `connectorId`, the connector verifies it again with the device key and publishes it on the local broker. Delivery is at most once, expired commands are skipped, acks return through the signed state upload and complete the same `DeviceService` wait as an MQTT ack. Queued state is relayed with the connector's receive time, and the cloud judges the device report's freshness against that time (up to 24 hours), so state held through a long outage is applied in order. Frames queued during an outage are signed when sent, so their capture time is the send time; frames signed in the same second get distinct storage keys. The frame endpoint authenticates before it buffers anything: the signature covers a signed `x-content-sha256` header, so unknown connectors, stale timestamps, a missing digest, a bad signature and a declared `content-length` over 2 MB are all refused from headers alone. The body is then read under a streaming cap, and its SHA-256 must equal the signed digest. Requests without `content-length` get 411. The per-IP budget is 300 requests per minute. Tested on SQLite with a simulated device. Not run against a broker or a real device. Device keys reach the connector by hand through `CONNECTOR_DEVICE_KEYS_FILE`, or by the key distribution below. |
| RTSP relay | Frame and clip selection by interval, polygon masks from `CONNECTOR_MASKS_FILE` (fail closed), edge selection, ffmpeg argument builder and subprocess runner, a signed frame upload to the cloud and a persistent frame queue for outages. Tested with a fake runner and a mock HTTP transport. The subprocess runner has not been run against ffmpeg or a real camera. With `RELAY_CLIP_FRAMES` set and `CONNECTOR_CLIP_UPLOAD_ENABLED` on, frames are muxed into an MP4 with ffmpeg and uploaded as a clip (see the clip row below). Otherwise, or if the clip fails or is refused, the newest frame is sent. |
| Connector device key distribution and rotation | Behind `feature.connector_device_keys`. The connector calls `POST /api/connectors/device-keys` with a signed request (strictly increasing timestamp, replay counter `last_keys_ts`). The reply is signed and lists the keys of devices in the connector's own org that are bound to it and not revoked, one keyset page of 50 per call (`after` is the last device id, `nextCursor` the next one). Each key is sealed with AES-GCM under a wrap key derived by HMAC from that connector's own signing key, with the connector id, device id, key version and slot as authenticated data, so another connector, device or version cannot open it. Keys are never logged or audited (the audit row `connector.device_keys_distributed` only has a count) and the connector keeps them in memory only, refreshing every `CONNECTOR_DEVICE_KEYS_REFRESH_S` when `CONNECTOR_DEVICE_KEYS_FROM_CLOUD` is on. Devices no longer listed are forgotten. Admins rotate with `POST /api/connectors/{id}/devices/{device_id}/rotate-key` (audit `connector.device_key_rotated`): the new key is shown once, the old one keeps verifying device reports and is still distributed to the connector for 24 hours, so commands signed with either verify during the overlap. The cloud signs commands with the new key immediately, so the device itself must be given the new key (reprovision or firmware update) before commands reach it. That device-side pickup is not built and the firmware has not been exercised with a rotated key. The per-IP budget is 30 requests per minute. Tested on SQLite with the connector client against a mock transport. |
| ONVIF discovery from the connector | Behind `feature.connector_discovery` on the cloud and `CONNECTOR_DISCOVERY_ENABLED` on the connector. The connector polls `POST /api/connectors/discovery/poll` (signed request and reply), runs one WS-Discovery probe for the requested 1 to 10 seconds with the shared parser and uploads addresses, XAddrs and announced names on `POST /api/connectors/discovery/results` (signed). Tested with the real connector client against the app with canned replies. The multicast socket itself (`visionpilot_core.onvif_discovery.probe`) has not run on a network, and a connector container needs host networking to see multicast. |
| Connector clip upload | Behind `feature.connector_clips`. `POST /api/connectors/clips/{source_id}` follows the frame endpoint: the signature covers a `kind: clip` field and the claimed `x-content-sha256`, and is checked with the clock, the declared `content-length` (cap 20 MB, 411 without it) and the connector's own camera before any body byte is read. The body is then read under a streaming cap, its digest must equal the signed one, a signature works once, the file must be an MP4 (`ftyp` box) and is stored through `services/storage.py` under `{org}/{source}/connector-clips/`. Audit `connector.clip_uploaded`. The per-IP budget is 30 per minute. An optional `x-event-id` header is part of the signed material (a captured upload cannot be re-linked) and must name an event of the same camera and org (404 otherwise). Every clip is a `connector_clips` row with `expires_at` from the camera or org media retention; the hourly retention sweep deletes the object, then the row, and a legal hold freezes it. The tenant export lists clips in `clips_manifest.json` (event id, size, hash, and the file when within the media budget) and tenant deletion removes the objects. A bucket lifecycle rule on the prefix is still a sensible backstop. The ffmpeg muxer (`clips.py`) has not been run against ffmpeg here. |
| BLE gateway | `BleGateway` interface and bridge plus `BleakGateway` (scan for the VisionPilot service UUID, chunked provisioning write after the setup code, read of a device-signed report). Tested with a fake `bleak` module. The GATT layout is defined in `apps/connector/visionpilot_connector/ble.py` and the firmware does not implement it yet, so nothing was run against an adapter or a device. Readings without a device signature are queued but the cloud drops them. Needs the `ble` extra and BlueZ on the host, so it is not in the container image. |
| Local MQTT gateway | `MqttGateway` interface and bridge plus `AiomqttGateway` (own-org subscriptions, reconnect loop, publish fails when disconnected). During an outage state is queued in SQLite (persists across restarts, bounded, oldest dropped) and commands are dropped. Tested with a fake `aiomqtt` module. Not run against a real broker. |
| Edge inference on the connector | Stage 0 frame-differencing motion gate and optional Stage 1 person check (OpenCV HOG people detector, needs OpenCV 4.x) before upload, with `EdgeStats.reduction` counting frames kept local. Tested on synthetic images; HOG only smoke tested on a blank image (OpenCV 4.10 in a throwaway install). The upload reduction on real footage has not been measured, and HOG is coarse (cloud inference still decides events). Enable with `CONNECTOR_EDGE_ENABLED` and `CONNECTOR_EDGE_REQUIRE_PERSON`. |

## Migrating from Mosquitto to EMQX

Do this when one Mosquitto node no longer fits (see SCALABILITY.md). Not run in the sandbox.

1. Run EMQX next to Mosquitto on a new port. Keep topics unchanged (`vp/{org}/{device}/{cmd,ack,state,hb,lwt}`).
2. Authentication: import device credentials from the registry through the built-in database authenticator (username is the device id, password hash is the stored PBKDF2 hash converted to an EMQX supported algorithm, or re-issue by `rotate-credentials`). Client certificate devices use the X.509 authenticator with the same CA.
3. Authorization: translate `render_acl` output into EMQX ACL rules, one rule set per device: allow subscribe to its own `cmd`, allow publish to its own `state`, `ack`, `hb`, `lwt`, deny everything else. Only platform services may publish to `cmd`.
4. Limits: set `max_connections`, per-client message rate and `max_packet_size` to match `infra/mosquitto` values.
5. Point `MQTT_URL` of one API replica at EMQX, check heartbeats and a relay command round trip, then move the rest. Devices reconnect to the new endpoint after a credential refresh or a DNS switch.
6. Live disconnect: replace `MQTT_DISCONNECT_COMMAND` with a call to the EMQX REST API `DELETE /api/v5/clients/{client_id}`.
7. Roll back by switching DNS or `MQTT_URL` back. Retained `state` messages are rebuilt by the next device report.
