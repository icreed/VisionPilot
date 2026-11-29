# Spec

Scope: take VisionPilot from the current monitoring MVP (RTSP sources, triggers, EMAIL and SMS actions) to a device platform with relay control, more actions, an on-site connector, a rules engine, production basics and differentiating AI features. Target customers are home users and small businesses.

## Requirements

1. Build every feature in `docs/FEATURES.md` and `docs/ROADMAP.md`. None is dropped. Items marked "later" are tracked and deferred, not removed.
2. Secure against attacks, following `docs/SECURITY.md`.
3. Support 500k registered and 300k active users, following `docs/SCALABILITY.md`. All lists use keyset pagination.
4. Admins manage user activity feature by feature (`docs/ADMIN_AND_FLAGS.md`).
5. Admins can turn features and UI components on or off without a deploy.
6. Meet the compliance posture in `docs/COMPLIANCE.md`.

## Non-functional requirements

### Security
- Argon2id (or bcrypt cost 12+) passwords, minimum length 10, breached-password check.
- 15 minute access tokens, rotating refresh tokens with reuse detection.
- Refresh token in an httpOnly, Secure, SameSite=Lax `__Host-` cookie. CSRF double-submit plus Origin check. No tokens in web storage.
- Server-side role checks on every request. Tenant scoping through one dependency. Cross-tenant 404 tests for each router.
- Redis token buckets per IP, user, key and org. Body size limits and outbound timeouts.
- SSRF guard (resolve, reject private and reserved ranges, pin IP, no redirects) for webhooks, camera URLs and connector-reachable URLs.
- Secrets encrypted at rest with key ids. Tokens, keys and recovery codes stored hashed, shown once.
- Append-only audit log. Security headers and CORS allow-list. Supply-chain scanning in CI.
- Signed device commands (Ed25519, HMAC fallback), nonce window, expiry, idempotency by `command_id`.
- MQTT over TLS 1.2+, one credential per device, per-device ACLs.
- Signed OTA, secure boot v2, flash encryption, anti-rollback.

### Scale (500k registered, 300k active)
- Planning figures: 30k peak concurrent web sessions, 600k cameras, 150k devices, 1,250 frames/s average and 6,250/s at peak, 2,500 heartbeats/s, 1.2M events/day, 3M audit rows/day.
- Keyset pagination: default page 50, maximum 200, opaque cursor, no total count by default. Applies to events, audit log, devices, cameras, notifications, admin user lists, API keys, webhook deliveries and search results.
- Composite indexes starting with `org_id` that match the sort. Monthly time partitions for `events`, `audit_log`, `device_state_history`, `usage_meter`, `webhook_deliveries`.
- Read replicas, PgBouncer, Redis with replicas, queue workers per class, per-tenant quotas, Socket.IO Redis adapter.
- Mosquitto first, EMQX when connections pass about 20k to 30k. Batched writes from the MQTT bridge.
- Load tests (k6, MQTT generator, frame replay) against Postgres, never SQLite.

### Compliance
- GDPR and CCPA rights through export and deletion. Retention enforced by the reaper. No face recognition or biometric identifiers.
- Audio off by default. Privacy masking before storage and model calls. Admin footage access only through logged impersonation.
- SMS and voice gated on 10DLC and consent records. Card data stays with the payment processor (SAQ A).
- Hardware: pre-certified ESP32 module, FCC Part 15B, CE RED, RoHS, WEEE, CRA readiness, EN 303 645 baseline. SBOM in CI.

## Safety constraints

- The relay is a low-voltage dry contact only (for example 30 V DC, 1 A). It never switches mains. Mains loads use certified third-party plugs.
- The device enforces safety independent of the cloud: max on-time, auto-revert to safe state, manual override with lockout, actuation rate limit.
- Stale commands are never queued for offline devices. They fail.
- A relay action succeeds only when reported state matches the request.
- The relay is not for life-safety functions. Egress locks need an installer-chosen fail-open or fail-secure setting.
- Third-party devices use a lower trust tier, platform-side max on-time and rate limits, and explicit target confirmation at setup.
- No autonomous offensive capability. The audit log is append-only. `docs/ARCHITECTURE.md` section 8 applies.
- Kill switch flags (`kill.*`) can disable OTA and relay commands immediately.

## Data model additions

| Table | Purpose |
|---|---|
| `flag`, `flag_rule`, `flag_audit` | Feature flags, scoped overrides, change history |
| `device` (extend), `device_credential`, `device_state`, `device_state_history` | Registry, per-device broker credential, latest state, change history |
| `device_command` | Signed command, nonce, expiry, status, ack and observed state |
| `firmware_release`, `ota_rollout` | Signed images, staged rollouts, halt state |
| `signing_key` | Platform signing keys with ids, active set |
| `push_subscription` | Web Push endpoints per device |
| `webhook_target`, `webhook_delivery` | Outbound webhook config, delivery log |
| `user` (extend), `session`, `invite`, `reset_token`, `email_verification`, `totp_secret`, `recovery_code` | Accounts and sessions |
| `oncall_schedule`, `oncall_shift`, `escalation_policy`, `notification_pref`, `quiet_hours` | Notifications |
| `camera` (extend), `camera_health`, `privacy_mask` | Onboarding, tamper, masking |
| `plan`, `subscription`, `usage_meter`, `quota_override`, `model_cost` | Plans, metering, billing, cost |
| `api_key` | Public API keys |
| `export_job`, `deletion_request`, `retention_policy`, `legal_hold` | Compliance |
| `arming_mode`, `rule`, `rule_schedule`, `sensor_input` | Rules engine and fusion |
| `feedback`, `camera_threshold`, `few_shot_example` | Feedback learning |
| `event_embedding` | Semantic search (pgvector) |
| `eval_set`, `eval_run` | Evaluation harness |
| `incident`, `incident_item`, `monitoring_integration` | Alarm monitoring and timelines |
| `custom_detector` | Custom detectors |
| `connector`, `connector_credential` | On-site connector registration |
| `impersonation_session`, `suspension` | Admin controls |

Rules: every tenant table has `org_id` and a composite index starting with it. New migrations are separate files, the initial migration is never edited. Migrations must apply on SQLite for tests and Postgres for production.

## API surface

All under `/api`. List endpoints take `cursor` and `limit` and return `items` and `next_cursor`.

| Area | Endpoints (summary) |
|---|---|
| Flags | `GET /flags` (resolved map), `/admin/flags` CRUD, `/admin/flags/{key}/rules`, preview |
| Auth | login, refresh, logout, invites, password reset, email verify, TOTP enrol and verify, recovery codes, ws ticket |
| Devices | `/devices` CRUD and revoke, `/devices/{id}/commands`, `/devices/{id}/state`, provisioning claim, firmware and OTA admin |
| Actions | WEBHOOK, PUSH, VOICE, RELAY handlers in the registry. `/push/subscriptions` |
| Connector | `/connectors` register, heartbeat, frame and clip upload, config pull |
| Rules | `/rules`, `/arming`, `/sensors` |
| Cameras | `/cameras` onboarding, ONVIF discovery results, connection test, health |
| Notifications | on-call schedules, preferences, quiet hours |
| Billing | plans, usage, checkout and portal sessions, processor webhook |
| Public API | `/keys`, `/webhooks`, rate limit headers |
| Compliance | `/exports`, `/deletions`, `/retention` |
| AI | `/feedback`, `/search`, `/triggers/draft`, `/eval`, `/detectors`, `/incidents` |
| Admin | `/admin/users`, `/admin/orgs`, per feature-area activity views, suspend, impersonate, quotas, audit, CSV export |
| Ops | `/metrics`, `/healthz`, `/readyz` |

## Protocol summary

- Topics: `vp/{org}/{device}/cmd` (cloud to device), `.../ack`, `.../state` (retained), `.../hb` (device to cloud). QoS 1 for commands and acks. Port 8883, TLS 1.2+.
- Command envelope: `device_id`, `command_id`, `nonce`, `issued_at`, `expires_at`, `action`, `params`, `signature`. Typical expiry 30 s. Signature covers every field.
- Flow: sign and publish, device verifies, device acks (`accepted` or `rejected` with reason), device reports state, cloud marks success only when state matches. Timeout is a failure.
- Heartbeat every 60 s with firmware version, uptime, RSSI, relay state and safety timers. Last will publishes `offline`. Three missed heartbeats mark a device offline.
- Provisioning over BLE or a temporary AP (closes after 10 minutes), device registered `pending` and activated on the first signed heartbeat. Factory reset by a 10 second button hold.
- OTA: Ed25519-signed images and manifests, dual partition, rollback if not healthy, staged rollout.
- Flags: client map from `GET /api/flags`, refreshed on interval or Socket.IO `flags.changed`. Evaluation order user, org, plan, global, default. Kill switches override lower scopes.

## Global definition of done (every task)

1. Behind a feature flag (default on for existing features) and 404 when off.
2. List endpoints keyset paginated with an org-first index.
3. Pydantic bounds, tenant scoping, cross-tenant test, audit rows for sensitive actions.
4. Admin activity view entry for its feature area (see 00-cross-cutting).
5. Unit tests, `make lint`, `make test-py` and web typecheck green.

## Traceability: docs/FEATURES.md to task files

| FEATURES.md section and item | Task |
|---|---|
| Accounts: invites, password reset, email verification, two-factor, httpOnly cookie sessions | P5-01 to P5-05 |
| Notifications: on-call schedules, quiet hours, channel preferences | P5-06 to P5-08 |
| Notifications: PWA push | P2-04 |
| Camera onboarding: ONVIF, wizard, connection test, tamper and offline alerts | P5-09 to P5-13 |
| Camera onboarding: browser camera, MJPEG and HLS sources | P5-31 |
| Plans: metering, quotas, billing, cost tracking | P5-14 to P5-17 |
| Public API: API keys, outbound webhooks, rate limits | P5-18 to P5-20 |
| Compliance features: export, deletion, retention UI, privacy masking | P5-21 to P5-24 |
| Operations: metrics, tracing, deployment config, load testing, Postgres run | P5-25 to P5-29 |
| Rules engine: conditions, schedules, arming modes | P4-01 to P4-03 |
| Cross-camera and sensor fusion | P4-04, P4-05 |
| Feedback learning | P6-01, P6-02 |
| Natural-language triggers | P6-03 |
| Semantic search | P6-04 |
| Evaluation harness | P6-05 |
| Edge inference | P3-05 |
| Alarm monitoring and incident timelines | P6-06, P6-07 |
| Custom detectors | P6-08 |
| Admin AI view, spend cap and disable | X-15 (AI features row) |
| Actions: EMAIL, SMS | P2-01 |
| Actions: WEBHOOK, VOICE, PUSH | P2-02, P2-03, P2-04 |
| Actions: RELAY | P1-04 |
| Connector and third-party devices | P3-01 to P3-04, P1-12 to P1-15 |

Items from the other docs: flags (X-05 to X-11), admin console (X-12 to X-16), pagination (X-04), security hardening (X-01 to X-03, X-17 to X-19, X-23, X-28), supply chain (X-20), PWA (X-21, X-22), scale infrastructure (X-24 to X-26), monitoring (X-27), hardware (P1), compliance checklist (P5-30).
