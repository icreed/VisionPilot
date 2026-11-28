# Provisioning and factory reset

## Setup code

On first boot the unit generates an 8 digit setup code and prints it on the serial console. At the factory, read it once and put it on the label. It is stored in NVS and survives a factory reset.

## Steps (temporary access point, implemented)

1. In the web app, open Devices and add a device. At the end of the wizard the app shows a one-time claim token. It expires.
2. Power the unit. With no configuration it opens the access point `VisionPilot-XXXX`. The Wi-Fi password is the setup code.
3. Join that network and open `http://192.168.4.1/`.
4. Enter the setup code, your Wi-Fi name and password, and the claim token. Save.
5. The unit joins your Wi-Fi and calls the API over HTTPS (`VP_API_BASE`, pinned CA) to exchange the token for its broker credential and signing key. Those secrets never cross the setup access point.
6. The unit connects to the broker over TLS. The platform marks the device active after the first signed heartbeat.

The access point closes after 10 minutes, after success, and after 5 wrong setup codes.

## BLE (planned)

The layout and framing are implemented in `src/ble` (setup code written first, payload in chunks of at most 180 bytes, status `ok` once the JSON is complete, report characteristic holds the signed state report). The glue is uncompiled and not started from `main.cpp`. Web Bluetooth is not implemented. Use the access point, or the connector later.

## Factory reset

Hold the button (GPIO0) for 10 seconds. The unit wipes Wi-Fi, the broker credential, the signing key and the org binding, drives the output to its safe state, restarts and re-enters provisioning. Then remove the device in the app, which revokes the credential on the broker side.

A short press toggles the output manually and starts a lockout (10 minutes by default) during which cloud commands are refused. The state report shows `override: true`.
