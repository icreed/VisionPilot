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
