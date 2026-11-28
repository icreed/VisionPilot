# 03 On-site connector

Phase 3. Depends on the device gateway work in phase 1. Sources: ROADMAP.md phase 3, HARDWARE.md (On-site connector), FEATURES.md (Edge inference, Connector).

- [ ] **P3-00** Connector and edge agent source kinds. Only the enum values are declared; no behaviour yet. Source: ROADMAP.md phase 3.
  - Accept: enum values exist and are accepted by source routes.
- [ ] **P3-01** Connector packaging in `apps/connector`. Source: HARDWARE.md, On-site connector.
  - Accept: container or package for a mini PC, own credential, outbound connections only, no inbound ports, `connector` registration and heartbeat routes.
  - Accept: verifies command signatures before forwarding to devices.
- [ ] **P3-02** RTSP relay. Source: HARDWARE.md, On-site connector.
  - Accept: pulls LAN streams, applies privacy masking (P5-24), forwards selected frames or clips. Cameras never exposed to the internet.
- [ ] **P3-03** BLE gateway. Source: HARDWARE.md, On-site connector.
  - Accept: provisions nearby devices and bridges BLE sensors and relays to the cloud.
- [ ] **P3-04** Local MQTT gateway. Source: HARDWARE.md, On-site connector.
  - Accept: local bridge keeps local devices working during an outage and queues state only, never commands.
- [ ] **P3-05** Edge inference on the connector. Source: FEATURES.md, Edge inference.
  - Accept: small local detector (motion and person) uploads only relevant frames, keeps working during short outages, upload volume reduction measured.
