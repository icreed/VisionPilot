# Verification checklist for what cannot run in the sandbox

The sandbox has no Docker, Postgres, Redis, Mosquitto, browsers or hardware. Everything below is
covered by tests with fakes (SQLite, in-memory lease, fake broker control), and none of it has
run against the real component. Run these before relying on the feature.

## Device broker (Mosquitto)

- [ ] `make mosquitto-config` then `docker compose up mosquitto`: broker starts with `include_dir` and the mounted `conf.d`.
- [ ] Claim a device, then connect with its password on 8883. After `rotate-credentials` and a reload, the old password is refused.
- [ ] With `MQTT_SYNC_DIR` and `MQTT_RELOAD_COMMAND` set, claim, rotate and revoke reach the broker within about 10 s without manual steps.
- [ ] Certificates: set `DEVICE_CA_*`, enable `feature.device_client_certs`, copy `optional/device-certs.conf` to `conf.d/`, restart. Issue a certificate, connect on 8884 with it and confirm the per-device ACL (own topics only).
- [ ] Revoke the device, wait for the reload, and confirm a new TLS handshake with the old certificate fails (CRL read on reload). Confirm Mosquitto accepts the CRL produced by `build_crl` (RSA or ECDSA CA key).
- [ ] Live disconnect: set `MQTT_DISCONNECT_COMMAND` for your broker (for example `mosquitto_ctrl ... dynsec disableClient {client_id}`), enable `feature.broker_live_disconnect`, revoke a connected device and confirm the session drops within one sync pass. Confirm the command works for a client authenticated by the password file or the cert listener, not only dynsec clients.
- [ ] Two or more API replicas with `MQTT_SYNC_DIR` on a shared volume: stop and start replicas while revoking devices. Confirm one `vp:lease:broker-sync` holder at a time (`redis-cli get vp:lease:broker-sync`), files stay valid, and the reload runs once per change.
- [ ] Redis outage: sync passes still run on the reconcile schedule, with the lease skipped or failing as documented in docs/SECURITY.md.

## Firmware BLE and sensors

- [ ] Build the firmware with PlatformIO (`pio run`): `src/ble/ble_gatt.cpp` and the `h2zero/NimBLE-Arduino` dependency have never been compiled. Fix any API mismatch for the pinned NimBLE version.
- [ ] Start `ble_start` from `main.cpp` while the provisioning window is open (not wired yet), then run the connector `BleakGateway.provision` against the device and confirm status `ok` and the payload arrives intact at the 247 byte MTU.
- [ ] Read the report characteristic with `BleakGateway.read` and confirm the connector parses the device's signed state report (including `sensors`).
- [ ] Wire real sensor pins into `StateInfo.sensors` and confirm the API stores them in `sensor_inputs` after an MQTT report from a real unit.

## Round 2 features (flagged, tested on SQLite with fakes)

- [ ] `feature.third_party_rate_limits`: against Postgres, register a Home Assistant or Shelly device, send more than `maxOnPerMinute` on-commands inside a minute and confirm the extra ones fail with "Rate limit" and an off command still works. Run two API replicas and confirm the limit holds across both.
- [ ] `feature.device_offline_notifications`: set `VAPID_PRIVATE_KEY`, subscribe a browser, enable `feature.push` and this flag, stop a real device and confirm a "Device offline" notification arrives within about 3 heartbeats (about 3 minutes), or at once on a last will.
- [ ] `feature.device_command_alerts`: with a device that stays silent, send a relay command and confirm a notification and a `device.command_timeout` audit entry after the ack timeout.
- [ ] Heartbeat safety timers: flash a unit, press the button, read the `hb` topic and confirm `safety_timers.override_remaining_s` counts down and the API accepts the report. Confirm older firmware without the field still activates and reports.

## Connector

- [ ] Run the connector container or a mini PC with real cameras, ffmpeg and a local broker. Confirm frame upload, the offline frame queue and the cloud to connector command channel.
- [ ] Device key distribution (`feature.connector_device_keys`): rotate a device key, confirm the connector holds both keys during the overlap and a relay command works before and after. Check on Postgres.
- [ ] Clip upload (`feature.connector_clips`): upload a signed clip larger than the cap (expect rejection) and one under it (expect storage in S3 or the configured store).
- [ ] Measure edge inference reduction (motion gate and HOG person check, OpenCV 4.x) on real footage and record the percentage of frames dropped.

## Rules engine and sensors

- [ ] On Postgres and Redis, run the 15 second rules evaluator with realistic rule counts. Confirm only one replica evaluates at a time (lease) and a pass finishes well inside 15 s.
- [ ] Arm and disarm with a real keypad or the API, trigger a contact sensor plus a camera person event inside the fusion window, and confirm one alert fires.
- [ ] Rules and sensors web pages: open them in a browser, create, edit and delete a rule and a sensor, and check form errors.

## Web and browser

- [ ] Turnstile: set real site and secret keys, fail a login enough times to trigger the step-up, solve the widget, and confirm the widget resets after a failed attempt.
- [ ] PWA: install the app in Chrome and Safari, confirm the service worker shell and offline page load without network and that no authenticated data is cached.
- [ ] Device pages: create first-party and third-party devices, confirm the third-party badge, notice, contact rating, fail-open or fail-secure choice and the "not for life-safety" notice render.
- [ ] Web Push end to end on FCM, Mozilla and Apple endpoints (only the RFC 8291 vector and a round trip are tested).

## Accounts and sessions (phase 5)

Tested on SQLite with `FakeEmailSender` (`apps/api/tests/test_accounts.py`). Not run:

- [ ] SMTP: set `EMAIL_BACKEND=smtp`, `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `ACCOUNT_FROM_EMAIL`, send an invite, a reset and a verification mail to a real mailbox, and confirm the `#token=` links open the web pages. `SmtpEmailSender` has never talked to a server.
- [ ] Apply migration `b4d6f8a0c234` on Postgres (`make db-upgrade`) and downgrade once. Only the generated Postgres SQL and a SQLite upgrade and downgrade were checked.
- [ ] Enrol a real authenticator app by typing the secret (the page shows the key and the `otpauth://` link, no QR image), log in with a code, then with a recovery code, and confirm clock drift of 30 seconds is accepted.
- [ ] Web: sign in over HTTPS and check in browser dev tools that `__Host-vp_rt` and `__Host-vp_csrf` are httpOnly, Secure, SameSite=Lax, Path=/, that nothing is in Local Storage, Session Storage or IndexedDB `vp-kv` except the push record id, and that a reload keeps you signed in. Try Safari, and Chrome on `http://localhost` (Secure cookies on plain http are browser dependent).
- [ ] Web: POST to `/api/session/refresh` and `/api/session/logout` from another origin (for example a local HTML form on another port) and confirm 403. Confirm logout without the `x-csrf-token` header is 403.
- [ ] Web: open the dashboard with live events and confirm the socket connects with a ticket, reconnects after the API restarts, and that a second connect with the same ticket is refused.
- [ ] Two tabs refreshing at once (documented limit in SECURITY.md).
- [ ] With `API_INTERNAL_URL` and `WEB_ORIGIN` behind a reverse proxy, confirm `X-Forwarded-For` reaches the API and login throttling uses the real client address (`TRUSTED_PROXIES` must include the Next server).
- [ ] Pages: invite, reset, verify, security and team pages were type-checked and built only. Click through each.
- [ ] Admin flow: turn `feature.two_factor` on while an owner is signed in and confirm the owner is pushed to the enrolment page and cannot reach other pages until enrolled.

## Notifications, onboarding and camera health (phase 5)

Tested on SQLite with fake channel senders, a fake frame grabber, canned SOAP and synthetic frames (`apps/api/tests/test_notifications.py`, `test_camera_onboarding.py`, `apps/ingest/tests/test_tamper.py`). Not run:

- [ ] Apply migration `c5e7a9b1d345` on Postgres (`make db-upgrade`) and downgrade once. Only a SQLite upgrade and a schema comparison against the models were checked. Confirm the `ix_camera_sources_liveness`, `ix_oncall_pages_due` and `ix_held_notifications_due` indexes are used (`EXPLAIN`) with a few hundred thousand rows.
- [ ] Real channels: with Twilio, SMTP and VAPID configured and `NOTIFICATIONS_DRY_RUN=false`, send an on-call test page to a user with all four channels chosen and confirm each arrives. Voice also needs `VOICE_REGISTRATION_CONFIRMED=true` and a recorded consent.
- [ ] Quiet hours across a daylight-saving change in a real zone (the window end uses wall-clock time in the user's zone; only fixed-offset cases are tested).
- [ ] On-call escalation with two replicas running the sweep against Postgres (SQLite cannot show a real race; the conditional UPDATE claim is the only guard).
- [ ] Web: preferences, on-call, camera alerts card and the camera wizard were type-checked and built only. Click through each, including the wizard with the connection test on and off, and "Use this device's camera instead".
- [ ] ONVIF profiles against a real camera with a public address: GetCapabilities, GetProfiles, GetStreamUri, WS-Security digest, and a camera that returns a LAN address in its stream URI. Also a camera that wants a time-synchronised `Created` stamp (clock skew handling is not built).
- [ ] ONVIF from the connector: a connector-side discovery and profile read is not built. A camera on a private LAN cannot be read through the API because of the SSRF guard, which is intended.
- [ ] Connection test: `ffprobe` and `ffmpeg` flags (`-protocol_whitelist`, `-rtsp_transport tcp`, `-timeout`, `-rw_timeout`, `scale='min(640,iw)':-2`) were written from the documentation and never executed. Run against an RTSP camera, an MJPEG URL, an HLS playlist, a wrong password, a wrong path, a closed port and a black-hole address, and confirm the fixed error messages match the cause.
- [ ] Ingest health report: run `visionpilot-ingest` with a real source and confirm a `CameraHealthReport` arrives on `vp:cameras:health` every 30 seconds, `last_frame_at` moves, unplugging the camera produces one offline alert after `CAMERA_OFFLINE_SECONDS`, and plugging it back produces one recovery alert.
- [ ] Tamper thresholds on real footage: cover the lens with a hand and with tape (day, night, infrared mode), blur it, and move the camera by a few degrees. Look for false positives from a person standing close, headlights, infrared cut filter switching, auto exposure and wind. `DARK_MEAN`, `DARK_STD`, `UNIFORM_STD`, `SHARPNESS_RATIO`, `MATCH_NCC`, `SHIFT_PIXELS` and `MIN_MATCH_FRACTION` in `apps/ingest/visionpilot_ingest/tamper.py` are first guesses.
- [ ] A camera that stays moved keeps its tamper alert open until its view returns or ingest restarts (no re-baseline action is built). Decide on a manual re-baseline.
- [ ] Health report load: 1,000 or more cameras, check Redis stream length and the `last_frame_at` write rate on Postgres.

## Camera sources and ingest

- [ ] ffmpeg: MJPEG and HLS URL sources through the egress proxy, including a redirect to a private address (expect refusal).
- [ ] MediaMTX: browser camera over WebRTC, and the hook secret in a header or Basic auth (query form off by default).
- [ ] ONVIF discovery on a real LAN with a real camera.
- [ ] Multicast reaching the API host from the camera VLAN (a Docker bridge network does not forward it).

## Firmware and OTA

- [ ] `pio run` for the real board, then run on an ESP32: Wi-Fi, SNTP, MQTT over TLS with the pinned CA, last will, 60 second heartbeat, relay polarity, button override and 10 second factory reset.
- [ ] Temporary AP provisioning: closes after 10 minutes or on success.
- [ ] OTA: implement the Ed25519 verifier (the default refuses every image), then test download, dual partition rollback, anti-rollback counter, staged rollout, `kill.ota`, and document secure boot v2 and flash encryption.
- [ ] Ed25519 command envelopes with key ids: not built. Needs a firmware verifier and a migration plan from HMAC.
- [ ] Batched MQTT bridge writes: not built. Measure write load with many devices first.
- [ ] EMQX migration steps in docs/HARDWARE.md: run them once on a staging broker.
- [ ] Third-party protocols: Shelly Gen1 and MQTT, Tasmota `cmnd/stat/tele`, Home Assistant MQTT discovery are not built. The existing HTTP adapters have not run against real devices.

## Unclosed items and why

| Item | Why it is still open |
| --- | --- |
| P1-03 Ed25519 and key ids | Needs a firmware Ed25519 implementation and a hardware test. HMAC stays the only scheme. |
| P1-06, P1-08 firmware on hardware, BLE glue, Web Bluetooth | No ESP32, no PlatformIO toolchain, no browser here. |
| P1-07 signed OTA | Needs the Ed25519 verifier, a signing key ceremony and real flash partitions. |
| P1-09 real broker run | No Mosquitto or Docker. |
| P1-10 batched writes | Needs load numbers from a real broker and Postgres. Design is not justified without them. |
| P1-12 to P1-14 other protocols | Large adapters (Shelly Gen1 and MQTT, Tasmota MQTT, HA discovery) that cannot be tested without the devices or a broker. |
| P1-15 Matter and Zigbee | Deferred by the roadmap. |
| P1-16, P1-17 UI | Typecheck and build only, no browser test. |
| P2 real delivery | No FCM, Twilio or provider accounts. |
| P3 connector run, clip to event link, retention | Needs a container host, ffmpeg and real cameras. Linking clips to events is a feature still to design. |
| P4 UI and evaluator load | Needs a browser, Postgres and Redis. |
| Phases 5 and 6 | Out of scope for this task. |
