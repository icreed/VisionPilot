# Roadmap

Target customers are home users and small businesses. Enterprise features come later. Status values: **built** (in the repository today), **planned** (agreed, not yet built).

Related: [FEATURES.md](FEATURES.md), [HARDWARE.md](HARDWARE.md), [SECURITY.md](SECURITY.md), [SCALABILITY.md](SCALABILITY.md), [ADMIN_AND_FLAGS.md](ADMIN_AND_FLAGS.md), [COMPLIANCE.md](COMPLIANCE.md).

Declared enums already in `packages/core`: ActionType (EMAIL, SMS, VOICE, PUSH, WEBHOOK, RELAY), SourceKind (RTSP_DIRECT, CONNECTOR, EDGE_AGENT, BROWSER_CAMERA, HTTP_MJPEG, HLS), DeviceTransport (MQTT, HTTP, BLUETOOTH).

Cross-cutting requirements that apply to every phase:

- Capacity for 500k registered and 300k active users. All list endpoints use keyset (cursor) pagination.
- Every feature sits behind a feature flag that an admin can switch off (see ADMIN_AND_FLAGS.md).
- The admin console can inspect and manage user activity feature by feature.
- Security controls from SECURITY.md are part of each feature's definition of done.

## Phase 1: Device platform

| Item | Status |
|---|---|
| Device registry, provisioning, per-device credentials | planned |
| Signed commands (nonce, expiry), idempotency, device ack, cloud waits for reported state | planned |
| RELAY action handler (dry contact / low voltage only) | planned |
| On-device safety: max on-time, auto-revert, manual override, rate limit | planned |
| ESP32 firmware in `apps/firmware` | planned |
| Signed OTA updates | planned |
| Provisioning over BLE or temporary AP, factory reset | planned |
| Self-hosted MQTT broker (Mosquitto) with TLS and per-device ACLs | planned |
| Third-party devices: Shelly, Tasmota, Home Assistant, generic webhooks | planned |
| Matter and Zigbee | planned (later). Deliberately deferred: no code, flag or adapter exists, and nothing in the product claims support. Tracked as P1-15 in `.tasks/01-device-platform.md` (built through the connector or a bridge after phase 3) |
| Feature flags and admin toggle system | planned |
| Keyset pagination on all list endpoints | planned |

## Phase 2: Remaining actions

| Item | Status |
|---|---|
| EMAIL, SMS actions | built |
| WEBHOOK action | built, behind `feature.webhooks`, tested with a fake sender |
| PUSH action (web push for the PWA) | built, behind `feature.push`, crypto checked against the RFC 8291 vector, not tried on a real push service |
| VOICE action | built, behind `feature.voice`, not tried against Twilio; production needs number registration |
| PWA as mobile extension of the main platform | planned |

## Phase 3: On-site connector

| Item | Status |
|---|---|
| Connector and edge agent source kinds (abstraction) | built |
| Connector packaging (`apps/connector`), claim and signed heartbeat routes | built, behind `feature.connector`, tested with fakes, not run on a mini PC |
| RTSP relay | logic and ffmpeg command built, tested with a fake runner; not run against ffmpeg or a camera; no cloud receive path for relayed frames yet |
| BLE gateway and local MQTT gateway | interfaces and bridging logic built, tested with fakes; no real BLE adapter or broker client |
| Edge inference on the connector | planned |

## Phase 4: Rules engine

| Item | Status |
|---|---|
| Conditions | built backend behind `feature.rules_engine`, tested on SQLite; web pages for rules, arming and sensors built, not tried in a browser |
| Schedules | built backend, DST tested |
| Arming modes: home, away, night | built backend, audited |
| Cross-camera and sensor fusion (door contacts, motion, smoke inputs) | built backend; firmware does not report sensors yet |

## Phase 5: Production basics

Status: built behind feature flags and tested on SQLite with fakes. Open: counsel review (P5-30), tracing coverage and export (P5-26), and the first real Postgres CI run (P5-29). Nothing in this phase has run against real infrastructure, see VERIFICATION.md. Admin console activity management is tracked separately.

| Item | Status |
|---|---|
| Accounts: invites, password reset, email verification, two-factor | built behind `feature.invites`, `feature.password_reset`, `feature.email_verification`, `feature.two_factor`; tested on SQLite with a fake mailer; SMTP, authenticator apps and browsers not tried |
| httpOnly cookie session fix (replaces `sessionStorage` tokens) | built (`feature.cookie_sessions` gates the ticket endpoint); API side tested, Next route handlers type-checked and built only |
| Notifications: on-call schedules, quiet hours, per-user channel preferences, PWA push | built behind `feature.oncall`, `feature.quiet_hours`, `feature.channel_prefs` on the phase 2 push; tested on SQLite with fake channels; real SMS, voice, email and push providers and the web pages not run |
| Camera onboarding: ONVIF discovery, wizard, connection test | partial: ONVIF discovery from the API host, profile and stream URI reads (`feature.onvif_profiles`, canned SOAP only), the wizard (`feature.onboarding_wizard`, built only) and the connection test (`feature.connection_test`, fake grabber) are built; discovery from the connector is not, and nothing ran against a real camera or network |
| Browser camera, MJPEG and HLS sources | built behind `feature.browser_camera` and `feature.http_cameras`; tested with fakes, not run against MediaMTX, ffmpeg, real browsers or cameras |
| Tamper and offline alerts (blocked lens, moved camera) | built behind `feature.camera_offline_alerts` and `feature.tamper_alerts`; detectors tested on synthetic frames and the sweep on SQLite; thresholds never tried on a real camera |
| Plans and limits: metering, quotas, billing, per-tenant model cost tracking | built behind `feature.metering`, `feature.quotas`, `feature.billing`, `feature.cost_tracking`; tested on SQLite with a fake billing provider and locally signed webhooks; Stripe, Postgres partitions and the web pages not run |
| Public API: API keys, outbound webhooks, rate limits | built behind `feature.public_api`, `feature.outbound_webhooks`, `feature.public_api_rate_limits`; tested on SQLite with an injected sender and in-process rate limiter; no real receiver, Redis limiter or browser |
| Compliance: tenant export and deletion, retention settings UI, privacy masking and blur zones, consent notices, disclosure page | built behind `feature.tenant_export`, `feature.tenant_deletion`, `feature.retention_settings`, `feature.privacy_masking`, `feature.consent_notices`; tested on SQLite with in-memory storage and synthetic frames; real object store, Postgres cascades, ffmpeg and browsers not run; legal documents are drafts for counsel |
| Operations: metrics, tracing, deployment config, load testing, Postgres test run | built behind `feature.metrics` and `feature.tracing`; metrics output, the endpoint gate and the tracing no-op tested on SQLite; compose and Kubernetes manifests, the CI workflow and load scripts only syntax checked; nothing ran against Prometheus, an OTel collector, Docker, a cluster, k6 or real Postgres |
| Admin console with per-feature user activity management | planned |

## Phase 6: Differentiators

| Item | Status |
|---|---|
| Feedback learning: per-camera thresholds, few-shot examples to the VLM | built behind flags, off by default, offline fakes only |
| Natural-language trigger setup | built behind a flag, off by default, heuristic drafter only |
| Semantic search over footage | built behind a flag, off by default, hash embedder, pgvector unverified |
| Evaluation harness: precision, recall, cost per alert | built behind a flag, off by default, keyword judge only |
| Alarm-monitoring integration and incident timelines | built behind flags, off by default, legal review outstanding |
| Custom detectors from examples | built behind a flag, off by default, keyword judge only |
| Admin AI view with per-org spend cap and disable | built behind `feature.admin_activity_views` |
| Cross-camera tracking | not planned in phase 6 (fusion is P4-04 and P4-05) |

## Ordering rationale

Phase 1 comes first because the device safety model constrains everything that sends commands. Phase 2 reuses the same handler registry. Phase 3 depends on the device gateway work. Phase 4 needs sensor inputs from phases 1 and 3. Phase 5 is required before real customers, and its session and tenant export items close the security gaps listed in ARCHITECTURE.md section 10. Phase 6 builds on the event data and feedback that earlier phases collect.
