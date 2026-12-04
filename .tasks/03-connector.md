# 03 On-site connector

Phase 3. Depends on the device gateway work in phase 1. Sources: ROADMAP.md phase 3, HARDWARE.md (On-site connector), FEATURES.md (Edge inference, Connector).

- [x] **P3-00** Connector and edge agent source kinds. Built: CONNECTOR sources need `feature.connector` and a connector id, and cloud ingest never pulls them. Source: ROADMAP.md phase 3.
  - Accept: enum values exist and are accepted by source routes.
- [x] **P3-01** Connector packaging in `apps/connector`. Source: HARDWARE.md, On-site connector. Built behind `feature.connector`: package, claim, signed heartbeat, list, revoke, command verification. Not run on a mini PC or in Docker. Command channel built: signed outbound poll, `connector_commands` queue, devices bound with `connectorId`, state and ack upload (`/api/connectors/commands/poll`, `/state`). Web page at `/connectors` behind `feature.connector`. Not run against a broker.
  - Accept: container or package for a mini PC, own credential, outbound connections only, no inbound ports, `connector` registration and heartbeat routes.
  - Accept: verifies command signatures before forwarding to devices.
- [x] **P3-02** RTSP relay. Source: HARDWARE.md, On-site connector. Logic built and tested with a fake ffmpeg runner. Not run against ffmpeg or a camera. Site-side polygon masks load from `CONNECTOR_MASKS_FILE` and are wired in the main loop (fail closed). Signed frame upload endpoint `/api/connectors/frames/{source_id}` feeds `vp:candidates`; frames queue on disk during outages. Not run against ffmpeg, a camera, Redis or S3.
  - Accept: pulls LAN streams, applies privacy masking (P5-24), forwards selected frames or clips. Cameras never exposed to the internet.
- [x] **P3-03** BLE gateway. Source: HARDWARE.md, On-site connector. Interface and bridge built; `BleakGateway` implemented and tested with a fake `bleak`. The firmware now defines the same GATT layout (`apps/firmware/src/ble`), and a shared vector file makes a connector test and a firmware host test fail on drift. The firmware glue is uncompiled and nothing has run against a device or adapter.
  - Accept: provisions nearby devices and bridges BLE sensors and relays to the cloud.
- [x] **P3-04** Local MQTT gateway. Source: HARDWARE.md, On-site connector. Interface and bridge built; `AiomqttGateway` implemented and tested with a fake `aiomqtt`. Queues state only, in a persistent SQLite queue. Not run against a broker.
  - Accept: local bridge keeps local devices working during an outage and queues state only, never commands.
- [x] **P3-05** Edge inference on the connector (stages 0 and 1). Source: FEATURES.md, Edge inference. Built: motion gate, optional HOG person check, `EdgeStats.reduction`, offline frame queue. Tested on synthetic images; reduction on real footage not measured; HOG needs OpenCV 4.x.
  - Accept: small local detector (motion and person) uploads only relevant frames, keeps working during short outages, upload volume reduction measured.

## Review follow-up (camera sources review)

- [x] MJPEG/HLS egress: loopback egress proxy in ingest checks every connection (redirects, segments, pinned IP); deploy egress policy documented in SECURITY.md. Not run against ffmpeg.
- [x] MediaMTX hook secret moved to header or Basic auth, query form off by default. Not run against MediaMTX.
- [x] `TRUSTED_PROXIES` safe by default, trust-all refused, tests with and without trusted proxies.
- [x] Voice caps atomic (see 02).

## Phase 3 close-out

- [x] Cloud to connector command channel, frame upload endpoint, persistent state and frame queues, mask wiring, connector web page, real BLE and local MQTT clients, edge stages 0 and 1.
- [ ] Not verified here: a mini PC or container run, ffmpeg, real cameras, a broker, BLE hardware, Postgres and Redis behind the new endpoints.
- [x] Round 2: device key distribution with per-connector sealing and rotation overlap (`feature.connector_device_keys`), signed clip upload with a size cap (`feature.connector_clips`), connector picker in the add-device form, Turnstile widget reset after a failed login. Built and tested with fakes on SQLite; not run against ffmpeg, a real browser, Postgres, Redis or S3. The device side of a key rotation (the device learning the new key) is not built.
- [ ] Still open after round 2 (all need hardware or real infra, see docs/VERIFICATION.md): compile and run the firmware BLE GATT glue on hardware, device-side key rotation, measuring edge reduction on real footage, cloud-side privacy masks (P5-24 remains open for ingest).

- [x] Round 3 (gap closure): connector clips now carry an optional signed `x-event-id` and are rows in `connector_clips` (migration `b2d4f6a81c03`). The event must belong to the same camera and org. Clips follow the camera or org media retention, are reaped hourly with event media (legal hold respected), appear in the tenant export (`clips_manifest.json`, objects within the media budget) and are removed on tenant deletion. Cloud-requested ONVIF discovery runs on the connector (`feature.connector_discovery`, `CONNECTOR_DISCOVERY_ENABLED`). Tested with fakes on SQLite; multicast and ffmpeg not run.
