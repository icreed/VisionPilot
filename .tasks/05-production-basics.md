# 05 Production basics

Phase 5. Required before real customers. Sources: ROADMAP.md phase 5, FEATURES.md, SECURITY.md, COMPLIANCE.md. The admin console is tracked in 00-cross-cutting (X-12 to X-16).

Phase status: every item is built behind a flag or as files, and each Status line says what was and was not run. Still unchecked: P5-31 (earlier partial work), P5-29 (Postgres CI never run) and P5-30 (counsel review).

## Accounts

- [x] **P5-01** Invites. Source: FEATURES.md, Accounts.
  - Accept: single-use token stored hashed, 7 day expiry, bound to a role, sent by email.
  - Status: built behind `feature.invites`. Tested on SQLite with a fake mailer (hashed single-use token, 7 day expiry, role bound, org scoped paginated list, revoke). SMTP delivery and the web pages are not run against a real mail server or browser, see docs/VERIFICATION.md.
- [x] **P5-02** Password reset. Source: FEATURES.md, Accounts.
  - Accept: same response whether or not the email exists, single-use hashed token valid 30 minutes, success revokes all sessions.
  - Status: built behind `feature.password_reset`. Tested: identical response for known and unknown addresses, single use, 30 minute expiry, all sessions revoked. SMTP and web pages not run for real.
- [x] **P5-03** Email verification. Source: FEATURES.md, Accounts.
  - Accept: unverified accounts cannot create actions that send messages. Tokens single-use and expiring.
  - Status: built behind `feature.email_verification`. Tested: single use, expiry, and 403 `email_unverified` when creating or enabling EMAIL, SMS, VOICE or PUSH trigger actions. Existing accounts must verify once the flag is on.
- [x] **P5-04** Two-factor. Source: FEATURES.md, Accounts.
  - Accept: TOTP with confirming code at enrolment, hashed recovery codes, admin roles required to enrol.
  - Status: built behind `feature.two_factor`. Tested: confirming code at enrolment, replay refusal, hashed single-use recovery codes, admin roles blocked until enrolled and unable to disable. Not tried with a real authenticator app; no QR image (key and otpauth link shown).
- [x] **P5-05** httpOnly cookie sessions. Source: FEATURES.md, Accounts; SECURITY.md, Cookie sessions.
  - Accept: refresh token in `__Host-` httpOnly Secure SameSite=Lax cookie via a Next route-handler proxy, CSRF token and Origin check, access token in memory only.
  - Accept: no `sessionStorage` or `localStorage` tokens remain. Closes the gap in ARCHITECTURE.md section 10.
  - Status: built behind `feature.cookie_sessions` (ticket endpoint). API tests cover tickets (30 seconds, single use, not a bearer token). Next route handlers and pages are type-checked and built only; cookies, CSRF and Origin behaviour are not verified in a browser, see docs/VERIFICATION.md.

## Notifications

- [x] **P5-06** On-call schedules. Source: FEATURES.md, Notifications.
  - Accept: rotations with time ranges and escalation to the next person when not acknowledged in time.
  - Status: built behind `feature.oncall`. Schedules, tiered shifts, pages and a 30 second escalation sweep (conditional UPDATE claim, so replicas cannot double escalate). Tested on SQLite with fake channels: rotation boundaries, escalate then exhaust to admins, acknowledge stops escalation, org scoping, cursor pagination. Camera offline and tamper alerts page the schedule when it exists. Event-triggered paging from detection triggers is not wired (use a push or SMS action). Web UI built and type-checked only.
- [x] **P5-07** Quiet hours. Source: FEATURES.md, Notifications.
  - Accept: per user, non-critical alerts held or downgraded to push, critical can bypass when allowed.
  - Status: built behind `feature.quiet_hours`. Per user window with time zone and midnight wrap, hold or push-only mode, critical bypass (default on). Held alerts are stored and released by a minute sweep. Applies to system alerts and, through the delivery gate, to trigger deliveries whose target is a team member. Tested: window maths, hold, release once, bypass, downgrade. DST edges not tested.
- [x] **P5-08** Per-user channel preferences. Source: FEATURES.md, Notifications.
  - Accept: per severity choice of email, SMS, voice, push, honored by the dispatcher.
  - Status: built behind `feature.channel_prefs`. Per severity choice of email, SMS, voice and push, honoured by the dispatcher and the delivery gate (turned-off channel marks the delivery SUPPRESSED with the reason). Defaults apply while the flag is off. Tested with fake senders. Real SMS, voice and email providers not tried.

## Camera onboarding

- [x] **P5-09** ONVIF discovery. Source: FEATURES.md, Camera onboarding.
  - Accept: WS-Discovery from the connector lists cameras with profiles and stream URIs.
  - Status: partial. `GET /api/sources/onvif/discover` (`feature.onvif_discovery`) runs WS-Discovery from the API host and returns addresses. New: `POST /api/sources/onvif/profiles` (`feature.onvif_profiles`) reads GetCapabilities, GetProfiles and GetStreamUri with a WS-Security digest, tested on canned SOAP (host pinning, rtsp-only, userinfo stripped, DOCTYPE refused). Round 2: discovery now runs from the connector. Behind `feature.connector_discovery` an admin posts `/api/connectors/{id}/discovery`; the connector polls `/api/connectors/discovery/poll` (signed reply), runs the shared WS-Discovery code (`visionpilot_core.onvif_discovery`) and returns the cameras on `/api/connectors/discovery/results` (signed). The cloud sanitises the list again, stores it for a day and serves it cursor paginated at `/{id}/discovery/{discovery_id}/cameras`. Tested end to end with the real connector client over the test ASGI app and canned WS-Discovery replies (host pinning, DOCTYPE refusal, replay, tenant isolation, flag off). Multicast on a real LAN and a real camera not tried, see docs/VERIFICATION.md.
- [ ] **P5-31** Browser camera, MJPEG and HLS sources. Source: FEATURES.md, Camera onboarding. Added with this work.
  - Accept: `BROWSER_CAMERA` publishes through WHIP to MediaMTX with single-use hashed publish tokens, a persistent streaming banner with Stop, secure-context check and Wake Lock. `HTTP_MJPEG` and `HLS` sources pass the SSRF check. All behind flags (`feature.browser_camera`, `feature.http_cameras`).
  - Status: partial. Built and tested with fakes (token single use and expiry, flag gating, org isolation, MediaMTX hook decisions, URL rules, ffmpeg arguments). Not verified: MediaMTX config keys and hook payload for the pinned version, WHIP from real browsers (iOS Safari in particular), the kick call, ffmpeg reading MJPEG and HLS, Wake Lock and banner on devices, DNS rebinding gap (see SECURITY.md). Limits and consent: FEATURES.md, HARDWARE.md, COMPLIANCE.md.
  - Note (phase 5 onboarding): the wizard (P5-10) covers IP cameras only and hands `BROWSER_CAMERA` to the classic dialog. Browser cameras are excluded from offline alerts (closing the tab is not an outage) and from the connection test.
- [x] **P5-10** Onboarding wizard. Source: FEATURES.md, Camera onboarding.
  - Accept: steps pick camera, credentials, test, zones, preset trigger, review.
  - Status: built behind `feature.onboarding_wizard`: pick (with ONVIF discovery), credentials (ONVIF profiles), test, zones, preset trigger, review. The camera is created when leaving the test step. Type-checked and built only; not clicked through in a browser. Browser cameras still use the classic dialog.
- [x] **P5-11** Connection test. Source: FEATURES.md, Camera onboarding.
  - Accept: grabs a frame and reports codec, resolution, latency and snapshot. Credentials encrypted, URLs pass the SSRF guard.
  - Status: built behind `feature.connection_test`. `POST /api/sources/test-connection` (admin, 10 per minute) tests a saved source (URL decrypted in memory) or an address with separate credentials. SSRF guard first, plain RTSP connects to the vetted IP, credentials never returned, logged or audited, tool errors mapped to fixed messages. Tested with a fake grabber. The ffprobe and ffmpeg grabber has not run against a real camera.
- [x] **P5-12** Offline alerts. Source: FEATURES.md, Camera onboarding.
  - Accept: no frames within threshold creates an event and notification.
  - Status: built behind `feature.camera_offline_alerts`. Ingest sends a health report every 30 seconds; a minute sweep marks cameras with no frame for `CAMERA_OFFLINE_SECONDS` (default 180) offline, writes a `camera_alerts` row once per outage and notifies admins or the on-call schedule, then records recovery. Browser cameras are excluded. Alert rows are not detection `events` (those need a trigger). Tested on SQLite.
- [x] **P5-13** Tamper alerts. Source: FEATURES.md, Camera onboarding.
  - Accept: blocked lens (variance loss, all-dark or uniform frame) and moved camera (feature-match shift against a reference) each create an event and notification.
  - Status: built behind `feature.tamper_alerts`. numpy detectors in apps/ingest (uniform, dark, sharpness loss against a baseline; keypoint match shift against a reference) with a 30 second confirmation window, tested on synthetic frames. Thresholds are untuned guesses and have not seen a real camera (night mode, IR cut, auto exposure). A permanently moved camera keeps alerting state until its view returns or ingest restarts.

## Plans, limits, billing, cost

- [x] **P5-14** Metering. Source: FEATURES.md, Plans.
  - Accept: per-org counters for cameras, frames analysed, VLM calls, actions by channel, storage bytes, in a partitioned `usage_meter`.
  - Status: built behind `feature.metering`. `usage_meter` is range-partitioned by month on Postgres and a plain table on SQLite (migration `d6f8a0b2c456`); the Postgres DDL has not been run. Counters are buffered (memory or Redis) and flushed as multi-row upserts every `METER_FLUSH_SECONDS`; cameras and storage are gauges refreshed every 15 minutes. `frames` counts published inference results, not every sampled frame. Tested on SQLite.
- [x] **P5-15** Quotas. Source: FEATURES.md, Plans.
  - Accept: plan limits with soft warning and hard block with a clear error, admin override per org.
  - Status: built behind `feature.quotas`. Camera create answers 403 `quota_exceeded` (metric, used, limit, plan) and sets `X-Quota-Warning` from the soft threshold; action planning skips dispatch at the hard limit; the inference worker skips Stage 3 while a Redis block key is set. Admin overrides (per org and metric, optional expiry, null means unlimited) are audited. Counters can overshoot by one flush interval across replicas.
- [x] **P5-16** Billing. Source: FEATURES.md, Plans; COMPLIANCE.md, PCI.
  - Accept: hosted checkout and portal, plan state follows processor webhooks (signature verified, idempotent), no card data stored.
  - Status: built behind `feature.billing`. Provider interface with a fake and a Stripe-shaped adapter (HMAC-SHA256 `t=,v1=` signatures, 5 minute replay window, unique `(provider, event_id)`, out-of-order events ignored). Tested with locally signed payloads and an injected transport. The adapter has not talked to Stripe.
- [x] **P5-17** Per-tenant model cost tracking. Source: FEATURES.md, Plans.
  - Accept: every model call records cost by org, camera and trigger, with margin report.
  - Status: built behind `feature.cost_tracking`. Inference results carry `model_usage`; the API stores one `model_costs` row per entry and serves a cursor-paginated margin report and a camera or trigger breakdown. Cost comes from `cost_micros_per_call` in the model binding params, zero when unset. Shared detector and pose cost is attributed to the first trigger that publishes on a frame, so frames that publish nothing carry no recorded detector cost.

## Public API

- [x] **P5-18** API keys. Source: FEATURES.md, Public API.
  - Accept: prefix plus secret shown once and stored hashed, scoped, revocable, last-used time, paginated list.
  - Status: built behind `feature.public_api`. Tested on SQLite: `vpk_` key shown once, SHA-256 stored, constant-time compare, scopes (`events:read`, `cameras:read`), revoke, last-used (at most once a minute), org-scoped cursor-paginated list, public app at `/api/public/v1` with docs at `/api/public/docs`. Web page `/settings/developers` built only.
- [x] **P5-19** Outbound webhooks. Source: FEATURES.md, Public API.
  - Accept: HMAC-SHA256 over timestamp and body, retries with backoff, delivery log, secret rotation, SSRF guard.
  - Status: built behind `feature.outbound_webhooks`. Tested with an injected sender: HMAC-SHA256 over `t.body`, six attempts with 30 s to 6 h backoff, replica claim, delivery log, 24 hour rotation overlap (dual signature), SSRF refusal at creation and at send, auto-disable after repeated failures, log prune. Not run against a real receiver.
- [x] **P5-20** Public API rate limits. Source: FEATURES.md, Public API.
  - Accept: per key and per org token bucket by plan, `429` with `Retry-After`.
  - Status: built behind `feature.public_api_rate_limits`. Tested: per-key and per-org limits by plan (`public_api_rpm`), 429 with `Retry-After`. The limiter is the existing sliding window (not a token bucket); the Redis backend and two replicas were not run.

## Compliance features

- [x] **P5-21** Tenant export. Source: FEATURES.md, Compliance features.
  - Accept: async job packages events, configuration and media, delivered by a time-limited signed URL.
  - Status: built behind `feature.tenant_export`. Tested with in-memory storage: async job, ZIP with config, events, media manifest and media, secrets excluded, org scoping, signed link (15 minutes) audited, expiry deletion, failure recording. Large tenants and a real object store not run; no streaming writer yet.
- [x] **P5-22** Tenant deletion. Source: FEATURES.md, Compliance features.
  - Accept: grace period, then hard delete of rows and objects, receipt issued, audit tombstone without personal data, legal hold respected.
  - Status: built behind `feature.tenant_deletion`. Tested: owner plus slug plus password, grace period, cancel, hard delete of objects and rows, receipt (counts only, emailed, admin list), audit tombstone without personal data, legal hold blocks deletion and the reapers, retry after an object store failure. Postgres cascades not run.
- [x] **P5-23** Retention settings UI. Source: FEATURES.md, Compliance features.
  - Accept: per org and per camera retention bounded by plan, enforced by the reaper.
  - Status: built behind `feature.retention_settings`. Tested: per-org and per-camera days bounded by plan, new media takes the camera or org value, lowering retention pulls forward existing expiry, the reapers enforce it and skip held orgs. Web page `/settings/data` built only.
- [x] **P5-24** Privacy masking. Source: FEATURES.md, Compliance features. Connector side built (`CONNECTOR_MASKS_FILE`); ingest side and the cloud-managed mask editor are not.
  - Accept: polygon blur or black zones applied before frames leave the connector or ingest, masked regions never reach the VLM or storage.
  - Status: built behind `feature.privacy_masking`. Ingest applies black or blur polygons first in `_on_frame`, so motion, the stored JPEG and the VLM see only the masked image (numpy tests on synthetic frames); a mask error drops the frame. Cloud mask editor API and page, connector-format export. Limits: a masked camera records no clips (copied video cannot be masked), and the connector keeps its own mask file (no push). Not run with ffmpeg or a camera.

## Operations

- [x] **P5-25** Metrics. Source: FEATURES.md, Operations.
  - Accept: Prometheus endpoint with request rate and latency, queue depth, VLM latency, action outcomes, MQTT connections.
  - Status: built behind `feature.metrics`. Tested: text format, flag 404, 403 without token or network, bearer token and network allow list, route template labels (no raw paths). `vp_mqtt_connected` is the platform bridge state; a count of device connections needs broker stats (`$SYS`) and is not built. VLM latency is recorded in the inference worker and served from its `METRICS_PORT`. Not scraped by a real Prometheus.
- [x] **P5-26** Tracing. Source: FEATURES.md, Operations.
  - Accept: OpenTelemetry across API, ingest, inference and workers, event id as attribute.
  - Status: partly built behind `feature.tracing`, so this stays unchecked. `telemetry.span` is a no-op without `OTEL_EXPORTER_OTLP_ENDPOINT` and the `tracing` extra (tested); the event id attribute is tested with a fake tracer. Round 2 adds spans for ingest candidates and control messages, every API consumer (`consume.<name>`), the inference batch and all 22 scheduled sweeps (`sweep.<name>`), and W3C `traceparent` propagation across Redis streams: `Bus.publish` adds a `traceparent` field next to `data` while a span is active, consumers extract it and parent their span on it, and a missing or malformed field is ignored. Tested with a fake tracer and propagator (no collector needed). While fixing this the ingest control, clip and inference consumers were found to validate the raw stream fields instead of the `data` JSON; they now use `Bus.decode`. No export to a real collector was run, see docs/VERIFICATION.md.
- [x] **P5-27** Deployment config. Source: FEATURES.md, Operations.
  - Accept: production compose or Kubernetes manifests, env templates, health and readiness probes, migration job.
  - Status: built: `docker-compose.prod.yml`, `deploy/env.production.example`, `deploy/k8s/`, `deploy/README.md`. Tested only by parsing the YAML and checking probes, the migration job and that no secret values appear. Not applied with Docker or a cluster. Images run as root today, so the manifests do not set `runAsNonRoot`. The web app has no image.
- [x] **P5-28** Load testing. Source: FEATURES.md, Operations; SCALABILITY.md, Load test plan.
  - Accept: scripted scenarios for sessions, ingest, MQTT heartbeats, command round trip, event burst, webhooks, soak and failover, with pass criteria set before the run.
  - Status: built: `tools/loadtest/` and `criteria.json`, mirrored in SCALABILITY.md and checked by a test. The helpers are unit tested and the scripts compile. No scenario has run; the numbers in SCALABILITY.md are still assumptions until it does.
- [ ] **P5-29** Postgres test run. Source: FEATURES.md, Operations.
  - Accept: CI job runs the suite on real Postgres covering JSONB, CHECK constraints and concurrent transactions.
  - Status: written, never run, so this stays unchecked. `make test-pg` and the `postgres` job in `.github/workflows/ci.yml` run migrations and the `pg` marked tests (skipped on SQLite). Only the migrated schema is exercised: the whole suite is not run on Postgres because the fixtures build SQLite databases. Finding: enum columns are `native_enum=False` but SQLAlchemy 2 does not create the CHECK constraint. Migration `f8b0d2e4a678` now adds CHECKs for the phase 5 enum-like columns (Postgres only, no-op on SQLite) and the xfail became real pg tests, as did a test that creates a usage partition over rows already in the default partition. None of the pg tests has run. Verified on SQLite: one head and upgrade, downgrade, upgrade.

## Compliance readiness

- [ ] **P5-30** Compliance checklist and product behaviors. Source: COMPLIANCE.md.
  - Accept: audio off by default, recording consent and signage warnings, no face recognition, vulnerability disclosure page, DPA and sub-processor list drafts, before-first-hardware-sale checklist tracked and reviewed by counsel.
  - Status: built: audio is never captured (status endpoint says so), consent and signage notice behind `feature.consent_notices`, no face recognition statement, public `/security` page and `security.txt` (placeholder contact, domain and expiry), DPA and sub-processor drafts in `docs/legal/`, checklist in docs/COMPLIANCE.md. Left open: review by counsel has not happened, so this stays unchecked.
