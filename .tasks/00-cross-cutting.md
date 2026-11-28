# 00 Cross-cutting

Applies to every phase. The flag service, keyset pagination and security baseline are built together with phase 1 so later features ship behind flags and paginated from the start. Sources: SECURITY.md, SCALABILITY.md, ADMIN_AND_FLAGS.md, HARDWARE.md (PWA).

## Security hardening

- [x] **X-01** HTTP headers and CORS. Source: SECURITY.md, HTTP headers.
  - Accept: responses carry CSP, HSTS, nosniff, Referrer-Policy, Permissions-Policy and frame-ancestors none.
  - Accept: CORS allows only configured origins. A test checks a foreign origin is refused.
- [ ] **X-02** SSRF guard shared module. Source: SECURITY.md, SSRF protection.
  - Accept: rejects loopback, link-local (169.254.169.254), private, multicast and reserved ranges for IPv4 and IPv6, and non-https for webhooks.
  - Accept: pins the resolved IP, refuses or re-validates redirects, enforces timeouts and size caps, rejects userinfo in URLs.
  - Status: Partial (FEAT-004): `services/netguard.py` blocks ranges, non-https, userinfo and pins the resolved IP, with tests. `services/safefetch.py` is the fetch helper: it pins the resolved IP and enforces timeouts, size caps and redirect re-validation. Not done: explicit NAT64 and Teredo range blocks.
- [ ] **X-03** Input validation and request limits. Source: SECURITY.md, Input validation.
  - Accept: write endpoints reject unknown fields and enforce explicit bounds. Body size limit returns 413.
  - Accept: uploaded images are decoded and re-encoded, served with a server-chosen content type.
- [ ] **X-17** Append-only audit log. Source: SECURITY.md, Audit log.
  - Accept: no update or delete in application code, database role has no UPDATE or DELETE grant.
  - Accept: rows hold actor, org, IP, request id. Covers auth, role, flag, device command, impersonation, export, deletion and admin events.
- [ ] **X-18** Redis rate limiting. Source: SECURITY.md, Rate limiting.
  - Status: Partial (review fixes): sliding window per client IP on auth routes and per verified token (IP for unverified) on writes, as one atomic Lua script on Redis, wired when `RATE_LIMIT_BACKEND=redis` (default). X-Forwarded-For is trusted only from `TRUSTED_PROXIES`. Not done: per user, API key and org buckets, SMS and voice buckets, the outage alert, and a test against a real Redis.
  - Accept: token buckets per IP, user, API key and org. Stricter buckets on auth, SMS and voice. `429` with `Retry-After`.
  - Accept: fails closed on auth routes and open on reads when Redis is down, with an alert.
- [ ] **X-19** Secrets handling. Source: SECURITY.md, Secrets handling.
  - Accept: ciphertexts carry a key id and support rotation. Tokens, keys and recovery codes stored hashed.
  - Accept: log filter redacts Authorization, cookies and URL userinfo.
- [ ] **X-20** Supply chain checks in CI. Source: SECURITY.md, Dependency and supply chain.
  - Accept: pip-audit, pnpm audit, Trivy, secret scanning, dependency update bot, SBOM generation. Images pinned and non-root.
- [ ] **X-23** Tenant isolation tests. Source: SECURITY.md, Tenant isolation.
  - Accept: every router has a test where org A requests an org B object id and gets 404.
  - Accept: org scoping comes from one dependency. Object keys are org-prefixed and signed URLs are short-lived.
- [ ] **X-28** Credential and token baseline. Source: SECURITY.md, Authentication.
  - Accept: Argon2id (or bcrypt 12+), minimum length 10, breached-password check, 15 minute access tokens, refresh rotation with family revoke on reuse.
- [ ] **X-27** Security monitoring and runbooks. Source: SECURITY.md, Monitoring and incident response.
  - Accept: alerts on 401/403/429 spikes, device signature failures, impersonation use and per-org cost anomalies.
  - Accept: runbook for signing key and encryption key compromise (key sets with ids, forced session reset).

## Keyset pagination

- [ ] **X-04** Shared keyset helper and migration of all lists. Source: SCALABILITY.md, Pagination.
  - Accept: one helper encodes and validates opaque cursors (last tuple plus filter hash) and builds `(sort, id)` clauses.
  - Accept: default page 50, maximum 200, response `items` and `next_cursor`, no total by default. A tampered cursor returns 400.
  - Accept: events, audit log, devices, cameras, notifications, admin user lists, API keys, webhook deliveries and search all use it. No offset pagination remains.
  - Accept: matching org-first composite indexes exist. A test inserts more than 200 rows and walks all pages with no duplicates or gaps.
  - Status: Partial (FEAT-004): `app/pagination.py` with signed opaque cursors, clamp, 400 on tamper, walk test over 230 rows. Applied to events, sources, triggers, deliveries (cursor in `X-Next-Cursor`, body stays an array), admin users, flags and activity. Devices, notifications, API keys, webhook deliveries and search do not exist yet.

## Feature flags

- [ ] **X-05** Flag tables and service. Source: ADMIN_AND_FLAGS.md, Feature-flag model.
  - Accept: `flag` and `flag_rule` tables (kinds feature, ui_component, kill_switch, experiment). Evaluation order user, org, plan, global, default. Missing flag is off.
  - Accept: kill switches off at global ignore lower scopes. Percentage rollout is stable by hashed user id. Defaults live in code, existing features default on.
  - Accept: per-process cache of 30 seconds with Redis pub/sub invalidation.
  - Status: Partial (FEAT-004): `feature_flags` and `feature_flag_rules`, evaluation order, kill switch, stable rollout, 30 s per-process cache with local invalidation. Redis pub/sub invalidation is not built. `kill.relay_commands` is read uncached on every relay "on" command, so it takes effect on all replicas immediately.
- [ ] **X-06** `require_flag` dependency and worker checks. Source: ADMIN_AND_FLAGS.md, Evaluation API.
  - Accept: gated routers return 404 when off. Workers check flags before feature work.
- [ ] **X-07** Client flag endpoint. Source: ADMIN_AND_FLAGS.md, Evaluation API.
  - Accept: `GET /api/flags` returns key to boolean for the current user and org, never rules. Socket.IO emits `flags.changed`.
  - Status: Partial (FEAT-004): `GET /api/flags` and `/api/flags/evaluate` return key to boolean. Socket.IO `flags.changed` is not built.
- [ ] **X-08** Admin flag API. Source: ADMIN_AND_FLAGS.md, Admin UI.
  - Accept: CRUD, scoped rules for plan, org and user, resolved preview for a chosen user, bulk actions, keyset paginated list.
  - Status: Partial (FEAT-004): CRUD, scoped rules, resolved preview and keyset list are built. Bulk actions are not.
- [ ] **X-09** Flag change audit. Source: ADMIN_AND_FLAGS.md, Audit of changes.
  - Accept: every create, edit, toggle and override records actor, key, scope, old and new value, reason, time. `kill.*` changes notify the admin channel.
  - Status: Partial (FEAT-004): every change is audited with actor, scope, old, new and reason. `kill.*` changes log a warning only, there is no admin channel yet.
- [ ] **X-10** Web `FlagsProvider`, `useFlag`, `FlagGate`. Source: ADMIN_AND_FLAGS.md, Web FlagGate component.
  - Accept: gate renders children when on, fallback when off, nothing while loading. Server components use a helper reading the same map.
  - Accept: refreshes on interval and on `flags.changed`.
- [ ] **X-11** Admin flag UI. Source: ADMIN_AND_FLAGS.md, Admin UI.
  - Accept: grouped list with search and override counts, detail page with rule table and history, confirmation for `kill.*` and critical flags.
  - Accept: org admins see active features for their org and cannot override platform flags.

## Admin console

- [ ] **X-12** Admin roles and access. Source: ADMIN_AND_FLAGS.md, Admin roles.
  - Accept: `platform_admin`, `support`, `billing` enforced server-side on `/api/admin`. 2FA required, rate limited, every call audited.
  - Accept: scoped org admin console for the user's own org.
- [ ] **X-13** Suspend user and org. Source: ADMIN_AND_FLAGS.md, Suspend and quotas.
  - Accept: suspension blocks login and API keys, revokes sessions, keeps data, requires a reason, is reversible.
  - Accept: suspended org pauses ingest and notifications. Devices keep on-device safe behavior.
  - Status: Partial (FEAT-004): user suspend and reactivate with reason, session revoke and per-request enforcement. Org suspension is not built.
- [ ] **X-14** Impersonation with audit. Source: ADMIN_AND_FLAGS.md, Impersonation.
  - Accept: only `platform_admin` and granted `support`, after 2FA re-entry, with reason and ticket, 30 minute maximum, UI banner.
  - Accept: token carries actor and subject, audit rows carry both. Blocked: password, 2FA, billing, account delete, API key creation. User sees it in security history.
- [ ] **X-15** Per-feature user activity views. Source: ADMIN_AND_FLAGS.md, Per-feature user activity management.
  - Accept: each view has search, filters, keyset pagination, metadata only by default. Each area below lists what is shown and the admin actions.
  - [ ] Accounts: logins, failures, 2FA, sessions, invites. Revoke sessions, force reset, reset 2FA, suspend.
  - [ ] Cameras and onboarding: status, tamper and offline history. Disable camera, change limits.
  - [ ] Triggers and rules: last fired, error rate. Disable trigger, pause rule.
  - [ ] Events and search: counts and search usage. No content actions by default.
  - [ ] Notifications: sent per channel, failures, opt-outs. Block channel, reset suppression.
  - [ ] Devices and OTA: versions, last seen, command history. Revoke device, block command, pin or roll back firmware.
  - [ ] Public API: keys, usage, rate-limit hits. Revoke key, change limits.
  - [ ] Webhooks: targets, delivery results. Disable target.
  - [ ] Billing and usage: plan, meters, cost. Override quota, change plan.
  - [ ] Compliance: exports, deletions, retention. Start or hold deletion, legal-hold retention.
  - [ ] AI features: feedback volume, detectors, model cost. Cap spend, disable feature.
- [ ] **X-16** Quota overrides and audited CSV export. Source: ADMIN_AND_FLAGS.md.
  - Accept: per-org overrides apply on the next check and are audited. Every view exports CSV, and the export is itself audited.
  - Accept: footage access only via impersonation or an explicit logged grant.

## Scale infrastructure

- [ ] **X-24** Database scaling. Source: SCALABILITY.md, Indexes, Database topology.
  - Accept: org-first composite and partial indexes, monthly partitions with detach and archive for events, audit_log, device_state_history, usage_meter, webhook_deliveries.
  - Accept: read-replica routing for lists and admin views with lag fallback, PgBouncer transaction mode config, slow-query log at 200 ms.
- [ ] **X-25** Redis caching and queue workers. Source: SCALABILITY.md, Redis and caching, Queue workers.
  - Accept: cache keys include org id and have TTLs. Separate queues per class (VLM, notifications, webhooks, exports, deletions, embeddings, OTA, evaluation).
  - Accept: at-least-once with idempotency keys, dead-letter queue with admin view, per-org concurrency cap, autoscale on depth and age.
- [ ] **X-26** Realtime scaling. Source: SCALABILITY.md, Realtime; SECURITY.md, Cookie sessions.
  - Accept: Socket.IO Redis adapter, room per org, one-time 30 second connection tickets.
  - Accept: object storage lifecycle (`_candidates/` 1 day, retention expiry, tiering, thumbnails at write, CDN signed URLs).

## PWA

- [ ] **X-21** PWA shell. Source: HARDWARE.md, PWA; ROADMAP.md phase 2.
  - Accept: manifest, installable, service worker that caches no authenticated API responses.
  - Accept: same API and flags as desktop.
  - Status: partial. `manifest.webmanifest`, SVG icons, `sw.js` (shell and offline page only, never caches API or cross-origin responses, push handler stub) and registration from the root layout are in `apps/web`. Typecheck and build pass. Not verified in a browser, no raster icons, no push subscription, so left unticked.
- [ ] **X-22** Mobile layouts and flows. Source: HARDWARE.md, PWA.
  - Accept: small-screen layouts for live view, event review, alert acknowledge, arming mode switch and device control with confirmation.
  - Status: partial. Header and nav scroll on small screens, dashboard and device pages wrap, device control has a confirmation dialog. Not done: alert acknowledge, arming mode switch, live view layout review. Not verified on a device.
  - Accept: Web Bluetooth provisioning where supported, with fallback to temporary AP or connector.
