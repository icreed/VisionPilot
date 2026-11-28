# 05 Production basics

Phase 5. Required before real customers. Sources: ROADMAP.md phase 5, FEATURES.md, SECURITY.md, COMPLIANCE.md. The admin console is tracked in 00-cross-cutting (X-12 to X-16).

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

- [ ] **P5-06** On-call schedules. Source: FEATURES.md, Notifications.
  - Accept: rotations with time ranges and escalation to the next person when not acknowledged in time.
- [ ] **P5-07** Quiet hours. Source: FEATURES.md, Notifications.
  - Accept: per user, non-critical alerts held or downgraded to push, critical can bypass when allowed.
- [ ] **P5-08** Per-user channel preferences. Source: FEATURES.md, Notifications.
  - Accept: per severity choice of email, SMS, voice, push, honored by the dispatcher.

## Camera onboarding

- [ ] **P5-09** ONVIF discovery. Source: FEATURES.md, Camera onboarding.
  - Accept: WS-Discovery from the connector lists cameras with profiles and stream URIs.
  - Status: partial. `GET /api/sources/onvif/discover` (`feature.onvif_discovery`) runs WS-Discovery from the API host and returns addresses only. Response parsing is unit tested. Not done: running from the connector, profiles and stream URIs. Multicast not tried on a real network.
- [ ] **P5-31** Browser camera, MJPEG and HLS sources. Source: FEATURES.md, Camera onboarding. Added with this work.
  - Accept: `BROWSER_CAMERA` publishes through WHIP to MediaMTX with single-use hashed publish tokens, a persistent streaming banner with Stop, secure-context check and Wake Lock. `HTTP_MJPEG` and `HLS` sources pass the SSRF check. All behind flags (`feature.browser_camera`, `feature.http_cameras`).
  - Status: partial. Built and tested with fakes (token single use and expiry, flag gating, org isolation, MediaMTX hook decisions, URL rules, ffmpeg arguments). Not verified: MediaMTX config keys and hook payload for the pinned version, WHIP from real browsers (iOS Safari in particular), the kick call, ffmpeg reading MJPEG and HLS, Wake Lock and banner on devices, DNS rebinding gap (see SECURITY.md). Limits and consent: FEATURES.md, HARDWARE.md, COMPLIANCE.md.
- [ ] **P5-10** Onboarding wizard. Source: FEATURES.md, Camera onboarding.
  - Accept: steps pick camera, credentials, test, zones, preset trigger, review.
- [ ] **P5-11** Connection test. Source: FEATURES.md, Camera onboarding.
  - Accept: grabs a frame and reports codec, resolution, latency and snapshot. Credentials encrypted, URLs pass the SSRF guard.
- [ ] **P5-12** Offline alerts. Source: FEATURES.md, Camera onboarding.
  - Accept: no frames within threshold creates an event and notification.
- [ ] **P5-13** Tamper alerts. Source: FEATURES.md, Camera onboarding.
  - Accept: blocked lens (variance loss, all-dark or uniform frame) and moved camera (feature-match shift against a reference) each create an event and notification.

## Plans, limits, billing, cost

- [ ] **P5-14** Metering. Source: FEATURES.md, Plans.
  - Accept: per-org counters for cameras, frames analysed, VLM calls, actions by channel, storage bytes, in a partitioned `usage_meter`.
- [ ] **P5-15** Quotas. Source: FEATURES.md, Plans.
  - Accept: plan limits with soft warning and hard block with a clear error, admin override per org.
- [ ] **P5-16** Billing. Source: FEATURES.md, Plans; COMPLIANCE.md, PCI.
  - Accept: hosted checkout and portal, plan state follows processor webhooks (signature verified, idempotent), no card data stored.
- [ ] **P5-17** Per-tenant model cost tracking. Source: FEATURES.md, Plans.
  - Accept: every model call records cost by org, camera and trigger, with margin report.

## Public API

- [ ] **P5-18** API keys. Source: FEATURES.md, Public API.
  - Accept: prefix plus secret shown once and stored hashed, scoped, revocable, last-used time, paginated list.
- [ ] **P5-19** Outbound webhooks. Source: FEATURES.md, Public API.
  - Accept: HMAC-SHA256 over timestamp and body, retries with backoff, delivery log, secret rotation, SSRF guard.
- [ ] **P5-20** Public API rate limits. Source: FEATURES.md, Public API.
  - Accept: per key and per org token bucket by plan, `429` with `Retry-After`.

## Compliance features

- [ ] **P5-21** Tenant export. Source: FEATURES.md, Compliance features.
  - Accept: async job packages events, configuration and media, delivered by a time-limited signed URL.
- [ ] **P5-22** Tenant deletion. Source: FEATURES.md, Compliance features.
  - Accept: grace period, then hard delete of rows and objects, receipt issued, audit tombstone without personal data, legal hold respected.
- [ ] **P5-23** Retention settings UI. Source: FEATURES.md, Compliance features.
  - Accept: per org and per camera retention bounded by plan, enforced by the reaper.
- [ ] **P5-24** Privacy masking. Source: FEATURES.md, Compliance features. Connector side built (`CONNECTOR_MASKS_FILE`); ingest side and the cloud-managed mask editor are not.
  - Accept: polygon blur or black zones applied before frames leave the connector or ingest, masked regions never reach the VLM or storage.

## Operations

- [ ] **P5-25** Metrics. Source: FEATURES.md, Operations.
  - Accept: Prometheus endpoint with request rate and latency, queue depth, VLM latency, action outcomes, MQTT connections.
- [ ] **P5-26** Tracing. Source: FEATURES.md, Operations.
  - Accept: OpenTelemetry across API, ingest, inference and workers, event id as attribute.
- [ ] **P5-27** Deployment config. Source: FEATURES.md, Operations.
  - Accept: production compose or Kubernetes manifests, env templates, health and readiness probes, migration job.
- [ ] **P5-28** Load testing. Source: FEATURES.md, Operations; SCALABILITY.md, Load test plan.
  - Accept: scripted scenarios for sessions, ingest, MQTT heartbeats, command round trip, event burst, webhooks, soak and failover, with pass criteria set before the run.
- [ ] **P5-29** Postgres test run. Source: FEATURES.md, Operations.
  - Accept: CI job runs the suite on real Postgres covering JSONB, CHECK constraints and concurrent transactions.

## Compliance readiness

- [ ] **P5-30** Compliance checklist and product behaviors. Source: COMPLIANCE.md.
  - Accept: audio off by default, recording consent and signage warnings, no face recognition, vulnerability disclosure page, DPA and sub-processor list drafts, before-first-hardware-sale checklist tracked and reviewed by counsel.
