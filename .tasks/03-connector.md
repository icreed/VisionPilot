# 03 On-site connector

Phase 3. Depends on the device gateway work in phase 1. Sources: ROADMAP.md phase 3, HARDWARE.md (On-site connector), FEATURES.md (Edge inference, Connector).

- [x] **P3-00** Connector and edge agent source kinds. Built: CONNECTOR sources need `feature.connector` and a connector id, and cloud ingest never pulls them. Source: ROADMAP.md phase 3.
  - Accept: enum values exist and are accepted by source routes.
- [x] **P3-01** Connector packaging in `apps/connector`. Source: HARDWARE.md, On-site connector. Built behind `feature.connector`: package, claim, signed heartbeat, list, revoke, command verification. Not run on a mini PC or in Docker. The cloud to connector command channel is not built.
  - Accept: container or package for a mini PC, own credential, outbound connections only, no inbound ports, `connector` registration and heartbeat routes.
  - Accept: verifies command signatures before forwarding to devices.
- [x] **P3-02** RTSP relay. Source: HARDWARE.md, On-site connector. Logic built and tested with a fake ffmpeg runner. Not run against ffmpeg or a camera. Masking is a hook (P5-24 supplies the mask); no cloud receive path for relayed frames yet.
  - Accept: pulls LAN streams, applies privacy masking (P5-24), forwards selected frames or clips. Cameras never exposed to the internet.
- [x] **P3-03** BLE gateway. Source: HARDWARE.md, On-site connector. Interface and bridge built and tested with a fake. No BLE adapter implementation.
  - Accept: provisions nearby devices and bridges BLE sensors and relays to the cloud.
- [x] **P3-04** Local MQTT gateway. Source: HARDWARE.md, On-site connector. Interface and bridge built and tested with a fake; queues state only. No broker client implementation, queue is in memory.
  - Accept: local bridge keeps local devices working during an outage and queues state only, never commands.
- [ ] **P3-05** Edge inference on the connector. Source: FEATURES.md, Edge inference.
  - Accept: small local detector (motion and person) uploads only relevant frames, keeps working during short outages, upload volume reduction measured.

## Review follow-up (camera sources review)

- [x] MJPEG/HLS egress: loopback egress proxy in ingest checks every connection (redirects, segments, pinned IP); deploy egress policy documented in SECURITY.md. Not run against ffmpeg.
- [x] MediaMTX hook secret moved to header or Basic auth, query form off by default. Not run against MediaMTX.
- [x] `TRUSTED_PROXIES` safe by default, trust-all refused, tests with and without trusted proxies.
- [x] Voice caps atomic (see 02).
