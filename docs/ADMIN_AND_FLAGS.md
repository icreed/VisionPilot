# Admin console and feature flags

Goal: a platform admin can see and manage what users do, feature by feature, and can turn any feature or UI component on or off without a deploy.

## Admin roles

- `platform_admin` (`PLATFORM_ADMIN`): full console, the only role that can write there.
- `support` (`SUPPORT`): read-only on the console (users, flags, activity, views, exports) and on billing pages. Every write answers 403.
- `billing` (`BILLING`): read-only on the console, and read and write on the billing admin routes (`/api/admin/plans`, quota overrides, usage, billing events, costs). Everything else answers 403.

Roles are enforced in `deps.py` (`require_platform_staff` for the console, `require_billing_staff` for the billing routes, `require_platform_admin` for model bindings, compliance, OTA releases and every console write). A platform admin grants or removes a role with `PUT /api/admin/users/{id}/platform-role` (reason required, audited as `user.platform_role_changed`, never on yourself, never removes the last admin). All three roles count as admin roles for the `feature.two_factor` enrolment rule. Admin routes are audited. Admin rate limits and the scoped org admin console are not built.

## Per-feature user activity management

Each feature area has its own admin view, so an admin can answer "what is this user doing with feature X" and act on it.

| Feature area | What the admin sees | Actions |
|---|---|---|
| Accounts | logins, failed logins, 2FA state, sessions, invites | revoke sessions, force reset, reset 2FA, suspend, unsuspend |
| Cameras and onboarding | cameras, status, tamper and offline history | disable camera, change limits |
| Triggers and rules | triggers, rules, last fired, error rate | disable trigger, pause rule |
| Events and search | event counts, search usage | none on content by default |
| Notifications | sent per channel, failures, opt-outs | block channel, reset suppression |
| Devices and OTA | devices, firmware versions, last seen, command history | revoke device, block command, pin or roll back firmware |
| Public API | keys, usage, rate-limit hits | revoke key, change limits |
| Webhooks | targets, delivery success, failures | disable target |
| Billing and usage | plan, meters, cost per tenant | override quota, change plan |
| Compliance | exports, deletions, retention | start or hold a deletion, extend retention for a legal hold |
| AI features | feedback volume, custom detectors, model cost | cap spend, disable feature |

Device keys and firmware: `feature.device_ed25519` (per-device Ed25519 command signing, off), `feature.device_key_push` (rotate keys over the signed channel, off) and `feature.ota` (firmware releases, staged rollout, pins, off) are risky and default off. `kill.ota` (default on) is read uncached and stops every offer at once when turned off. Platform staff manage releases at `/api/admin/firmware-releases` (create and sign, halt, resume, roll back, keyset pagination); org admins pin or preview a device at `/api/devices/{id}/ota-pin` and `/api/devices/{id}/ota`, and read key status at `/api/devices/{id}/keys`. Every change is audited (`firmware.release_created`, `firmware.rolled_back`, `device.ota_pinned`, `device.key_rotation_started`, `device.key_rotation_confirmed`, `device.command_key_activated`).

Each view supports search, filters and keyset pagination, and can export a CSV (itself audited). Activity data is metadata by default. Viewing footage requires impersonation or an explicit, logged access grant.

## Suspend and quotas

- **Suspend user:** blocks login and API keys, revokes sessions and tokens, keeps data. Devices stay on their safe on-device behavior.
- **Suspend org:** same for all members, and pauses ingest and notifications.
- **Quotas:** admin edits per-org overrides on any metered quantity. Changes take effect on the next check and are audited.
- All suspensions carry a reason and are reversible.

## Impersonation with audit

- Only `platform_admin` can impersonate, and only after re-entering a TOTP or recovery code. The admin must have 2FA enrolled. Granting `support` the right is not built.
- A required reason (10 to 500 characters) and ticket reference, a maximum duration (`IMPERSONATION_TTL_SECONDS`, 15 minutes by default, capped at 30), and a banner flag. `GET /api/auth/me` returns `impersonation: {sessionId, actorId, expiresAt}` while a session is active. The web banner itself is not built.
- The session token carries both identities (`sub` the subject, `act` the staff user, `imp` the session id). There is no refresh token. `deps.get_current_user` re-checks the `impersonation_sessions` row on every request, so ending the session, expiry, or the actor losing the platform admin role stops the token at once.
- Every request in a session writes an `impersonation.request` audit row with the staff user as actor, the subject as target, method, path, whether it was refused, and the request id.
- Impersonated sessions are read-only: every POST, PUT, PATCH and DELETE is refused (except `POST /api/auth/impersonation/end`), which covers password, 2FA, billing, account deletion and API key creation. GET is also refused on `/api/auth/2fa`, `/api/api-keys`, `/api/webhook-endpoints`, `/api/billing`, `/api/compliance`, `/api/push`, `/api/monitoring` (alarm integration endpoints and forward records) and `/api/admin`, so no secrets, exports or step-up flows are reachable. Staff, suspended, inactive users and the actor's own account cannot be impersonated.
- The user gets an email when a session starts and sees it in `GET /api/auth/security-history` (own account, cursor paginated). Org owners requesting the log is not built.
- Routes: `POST /api/admin/impersonation` (start), `GET /api/admin/impersonation` (sessions, staff read), `POST /api/auth/impersonation/end`. All behind `feature.impersonation` (default off), which answers 404 when off.

## Per-area views and CSV export

`feature.admin_activity_views` (default off) turns on `GET /api/admin/views/{area}` for `users`, `sessions`, `cameras`, `triggers`, `devices`, `api-keys`, `webhooks` and `audit`. Each returns `{items, nextCursor}` of metadata only (no stream URLs, secrets, token hashes or content), with `orgId`, `q`, `status` and `active` filters. Any platform role can read.

Admin actions need `PLATFORM_ADMIN`, a reason of 3 to 500 characters, and write an audit row with actor, tenant, old and new value and request id:

| Route | Audit action |
| --- | --- |
| `POST /api/admin/views/cameras/{id}/disable` | `camera.admin_disabled` |
| `POST /api/admin/views/triggers/{id}/disable` | `trigger.admin_disabled` |
| `POST /api/admin/views/devices/{id}/revoke` | `device.admin_revoked` |
| `POST /api/admin/views/api-keys/{id}/revoke` | `api_key.admin_revoked` |
| `POST /api/admin/views/webhooks/{id}/disable` | `webhook.admin_disabled` |
| `POST /api/admin/views/users/{id}/revoke-sessions` | `user.admin_sessions_revoked` |
| `POST /api/admin/views/users/{id}/reset-2fa` | `user.admin_2fa_reset` (not for staff or yourself; also ends sessions) |

`feature.admin_csv_export` (default off) adds `GET /api/admin/views/{area}/export.csv` with the same filters. Output is capped at 5000 rows (`X-Export-Truncated` says when it was cut), cells starting with `=`, `+`, `-`, `@`, tab or CR get a leading apostrophe, and each export writes an `admin.export` audit row (view, filters, row count, role). Not built: views for notifications, events and search, billing meters and compliance (use the existing admin routes and `/api/admin/activity`), and the footage access grant.

### AI features view, spend cap and disable

Behind the same `feature.admin_activity_views` flag (off: 404). `GET /api/admin/ai/orgs` lists one row per organization with `{items, nextCursor}` (filters `q`, `disabled`, `capped`): feedback count, custom detectors (total and published), embeddings stored this month, model cost, embedding cost, total spend, the cap and `overCap`. Costs are millionths of a US dollar for the current UTC month. Model cost comes from `model_costs`. Embedding cost is stored embeddings this month times `EMBEDDING_COST_MICROS` (default 0, so the offline hash provider costs nothing). Rows hold counts only, never prompts, summaries or vectors. Any platform role reads.

Writes need `PLATFORM_ADMIN` and a reason of 3 to 500 characters, and record old and new value:

| Route | Audit action |
| --- | --- |
| `PUT /api/admin/ai/orgs/{id}/spend-cap` (`spendCapMicros` or null to remove) | `ai.spend_cap_changed` |
| `POST /api/admin/ai/orgs/{id}/disable` | `ai.disabled` |
| `POST /api/admin/ai/orgs/{id}/enable` | `ai.enabled` |

A disabled org, or one whose month spend has reached its cap, gets 403 from semantic search, NL drafts, evaluation runs, custom detector runs and incident summary suggestions, and the embedding sweep and index run skip it. Other organizations are not affected. Existing data is kept. The cap is checked per request from a database sum, so a request that is already running can finish past the cap. The check does not reserve spend, so concurrent requests that all pass it before any cost is recorded can overshoot the cap. The overshoot is bounded by the cost of the requests in flight, which the per-org rate limits and quotas cap (evaluation runs and summaries per hour); treat the cap as a soft limit. The AI view is API only: there is no admin web page for it, and management goes through the `/api/admin/ai` routes. Columns: `organizations.ai_disabled`, `organizations.ai_spend_cap_micros` (migration `b8d0f2a4c579`).

## Feature-flag model

A flag is a named switch for a feature or a UI component.

```
flag
  key            "feature.rules_engine", "ui.dashboard.cost_widget"
  kind           feature | ui_component | kill_switch | experiment
  description
  default        on | off
  created_by, updated_by, updated_at
flag_rule
  flag_key
  scope          global | plan | org | user
  scope_id       null | plan id | org id | user id
  value          on | off
  priority       implied by scope
```

Evaluation order, most specific wins: user, org, plan, global, then the flag default. A missing flag is off. Kill switches ignore every scope below global when set to off, so an emergency disable cannot be overridden by a stray org rule.

Flags are organised by prefix: `feature.*` gates backend capability and its routes, `ui.*` gates a UI component or page, `kill.*` is for emergency disable of risky behavior such as OTA or relay commands.

## Evaluation API

- Server side: `flags.is_enabled(key, user, org)` in the API, backed by a per-process cache (30 seconds) with Redis pub/sub invalidation. Routers for gated features depend on a `require_flag("feature.x")` dependency that returns 404 when the flag is off, so disabled features do not reveal themselves.
- Client side: `GET /api/flags` returns the resolved map of flag key to boolean for the current user and org. It is small, cacheable for a short time, and contains only keys, never rules. The web app and PWA fetch it at start and on a refresh interval or Socket.IO `flags.changed` event.
- Background workers also check flags before doing feature work (for example, do not run the rules engine for an org with it off).
- Defaults are defined in code so a fresh environment works before any admin input.

## Web FlagGate component

```tsx
<FlagGate flag="ui.dashboard.cost_widget" fallback={null}>
  <CostWidget />
</FlagGate>
```

- Reads from a `FlagsProvider` context populated from `/api/flags`.
- Renders children when on, `fallback` when off, and nothing while loading unless `loadingFallback` is given.
- A `useFlag(key)` hook is available for logic such as hiding a nav item.
- Server components use a server helper that reads the same map.
- The gate is a convenience. The backend still enforces the flag, so tampering in the browser reveals nothing.

## Admin UI

- Flag list grouped by prefix, with search, current global state, and counts of overrides. Keyset paginated.
- Flag detail page: description, default, and the table of scoped rules. Add or remove an override for a plan, org or user. A preview box shows the resolved result for a chosen user.
- Toggle for a global switch has a confirmation step for `kill.*` and for flags marked critical.
- Bulk actions such as "turn off for all free plan orgs".
- Percentage rollout for experiments, hashed by user id so assignment is stable.
- Org admins can see which features are active for their org. They cannot override platform flags.

## Audit of changes

Every flag create, edit, toggle and override writes an audit row with actor, flag key, scope, old value, new value, reason and time. The flag detail page shows this history. Changes to `kill.*` flags also notify the admin channel. The audit table is append-only.

## Rollout of the system itself

The flag service is built in Phase 1 so every later feature ships behind a flag from the start. Existing features are registered with default on.

## Implementation notes (FEAT-004)

- Tables are `feature_flags` (global value, kind, critical, rollout) and `feature_flag_rules` (scope user, org or plan). Defaults live in `app/services/flags.py` and are written to the database the first time an admin lists or edits flags.
- Kill-switch flags (`kill.*`) with a global value of off ignore every scoped rule. Their value means "feature allowed", so on is normal operation.
- The 30 second cache is per process and cleared on local admin writes. Redis pub/sub invalidation across replicas is not built yet, so other replicas converge within the TTL. The one exception is `kill.relay_commands`, which relay dispatch reads uncached.
- Admin routes are `/api/admin/flags`, `/api/admin/users`, `/api/admin/activity` and `/api/admin/usage`. They require the platform admin role. 2FA and the `support` and `billing` roles are not built.
- Client map: `GET /api/flags` (alias `/api/flags/evaluate`). Socket.IO `flags.changed` is not built; the web app polls every 60 seconds.

## Rules engine flag

`feature.rules_engine` (default off) gates `/api/arming`, `/api/sensors` and `/api/rules`, the sensor intake in the device gateway, the rule check in the event consumer and the evaluator worker. The worker looks up the organisation's flag before doing any work and skips it when off. Enable it per org or user with a flag rule in the admin console. The web app shows Rules and Sensors pages (arming control, rule editor, sensor list and history) only when the flag resolves to on; `feature.rules_engine` is listed in the generic admin flags page like every other default flag, so per-org and per-user overrides need no extra UI. The UI has not been exercised in a browser. `feature.rules` is an older placeholder and gates nothing.

## Camera source flags

All default off and are editable in the admin flags page like any other flag.

| Flag | Gates |
|---|---|
| `feature.browser_camera` | Creating `BROWSER_CAMERA` sources, publish tokens, stop, and MediaMTX publish authorisation (switching it off stops new publishing) |
| `feature.http_cameras` | Creating `HTTP_MJPEG` and `HLS` sources |
| `feature.onvif_discovery` | `GET /api/sources/onvif/discover` |
| `feature.connector_discovery` | `POST/GET /api/connectors/{id}/discovery` and the connector poll and results endpoints. Default off. |
| `feature.onvif_profiles` | `POST /api/sources/onvif/profiles` |
| `feature.connection_test` | `POST /api/sources/test-connection` |
| `feature.onboarding_wizard` | The guided camera setup in the web app (UI only; the routes it calls have their own flags) |
| `feature.camera_offline_alerts` | Offline and recovery alerts from the offline sweep, and `GET /api/camera-alerts` |
| `feature.tamper_alerts` | Tamper alerts from ingest health reports, and `GET /api/camera-alerts` |

## Notification flags

All default off and are editable in the admin flags page like any other flag.

| Flag | Gates |
|---|---|
| `feature.oncall` | `/api/oncall/*` (schedules, shifts, pages, acknowledge) and paging of the on-call schedule by camera alerts |
| `feature.quiet_hours` | Quiet hour fields of `/api/notifications/prefs`, `GET /api/notifications/held`, and holding or downgrading in the dispatcher and the delivery gate |
| `feature.metering` | `/api/usage/*`, `/api/admin/orgs/{id}/usage`, and counting frames, VLM calls and actions |
| `feature.quotas` | Plan limits (camera create, action planning, VLM block key), `/api/admin/plans`, `/api/admin/orgs/{id}/quota-overrides` |
| `feature.billing` | `/api/billing/*`, the processor webhook and `/api/admin/billing/events` |
| `feature.cost_tracking` | Writing `model_costs` rows and `/api/admin/cost/*` |
| `feature.channel_prefs` | The channel choice of `/api/notifications/prefs`, and honouring it in the dispatcher and the delivery gate |

With a flag off the stored values are kept but ignored, and the defaults apply. The settings page shows only the cards whose flag is on.

## Account flags

Editable in the admin flags page like any other. Default off except `feature.cookie_sessions`.

| Flag | Gates |
|---|---|
| `feature.invites` | `/api/invites` (admin create, list, revoke) and `POST /api/auth/invites/accept` |
| `feature.password_reset` | `POST /api/auth/password-reset/request` and `/confirm` |
| `feature.email_verification` | `/api/auth/email-verification/send` and `/confirm`, and the 403 `email_unverified` check when adding or enabling EMAIL, SMS, VOICE and PUSH trigger actions |
| `feature.two_factor` | `/api/auth/2fa/*`, the code prompt at login for enrolled users, and the forced enrolment of OWNER, ADMIN and platform admin users |
| `feature.cookie_sessions` | `POST /api/auth/ws-ticket` (default on; the web app needs it for live events) |

## Public API and compliance flags

All default off except `feature.consent_notices`. Editable in the admin flags page. Platform staff also get `/admin/compliance` (legal holds, deletion receipts) while `feature.tenant_deletion` is on.

| Flag | Gates |
|---|---|
| `feature.public_api` | `/api/api-keys` and every route under `/api/public/v1` (403 for a key whose org has it off) |
| `feature.outbound_webhooks` | `/api/webhook-endpoints`, delivery queueing from new events |
| `feature.public_api_rate_limits` | Per-key and per-org limits on the public API (off means no limit) |
| `feature.tenant_export` | `/api/compliance/exports` |
| `feature.tenant_deletion` | `/api/compliance/deletion` (owner) and the admin compliance view. The deletion sweep still runs for a request that was already scheduled |
| `feature.retention_settings` | `/api/compliance/retention` |
| `feature.feedback_thresholds` | Per-camera threshold offset learned from feedback, its endpoints and its use by the event consumer. Off: no offset is applied (stored values are kept) |
| `feature.fewshot_examples` | Per-camera few-shot example endpoints and the example block in the bundle. Off: no block is attached |
| `feature.nl_triggers` | `/api/nl/drafts` and its confirm and discard actions. Off: 404. Existing triggers made from drafts keep running |
| `feature.semantic_search` | `/api/search/*` and the embedding sweep for the organisation. Off: 404 and no new embeddings (stored ones are kept) |
| `feature.eval_harness` | `/api/eval/*` evaluation sets, items and runs. Off: 404 and `make eval` is unaffected (it needs no flag or database). Stored results are kept |
| `feature.custom_detectors` | `/api/detectors/*`. Off: 404. Validation also needs `feature.eval_harness` (409 without it). Published detectors stay stored but are not listed while off |
| `feature.incidents` | `/api/incidents/*` incidents, timelines and suggested summaries. Off: 404. Stored incidents are kept and the daily prune still applies |
| `feature.alarm_monitoring` | `/api/monitoring/*` receivers and forwards, and the 15 second forward sweep for the organisation. Off: 404, new forwards refused and pending forwards cancelled. Risky, default off, legal review outstanding |
| `kill.alarm_forwarding` | Global emergency stop for forwarding to monitoring services. On is normal. Off cancels pending forwards at the next sweep and refuses new ones in every organisation. Read uncached, so it takes effect without waiting for the flag cache |
| `feature.privacy_masking` | `/api/sources/{id}/masks` editing. Existing masks keep applying when off |
| `feature.consent_notices` | Consent and signage notice in the camera wizard and Data and privacy page |
| `feature.metrics` | `GET /metrics` (default off; also needs `METRICS_TOKEN` or `METRICS_ALLOWED_NETWORKS`) |
| `feature.impersonation` | `/api/admin/impersonation`, `/api/auth/security-history` (default off) |
| `feature.admin_activity_views` | `/api/admin/views/*` and `/api/admin/ai/*` lists and actions (default off) |
| `feature.admin_csv_export` | `/api/admin/views/{area}/export.csv` (default off) |
| `feature.breached_password_check` | Breached-password check on invite accept and password reset (default off, also needs `BREACHED_PASSWORD_FILE`) |
| `feature.tracing` | OpenTelemetry init in the API at startup (default off; also needs `OTEL_EXPORTER_OTLP_ENDPOINT` and the `tracing` extra) |

Plan limits editable at `/api/admin/plans` accept four extra keys besides the usage metrics: `public_api_rpm`, `media_retention_max_days`, `event_retention_max_days` and `webhook_rows_per_sweep` (webhook deliveries one endpoint may send per 15 second sweep; unset means `WEBHOOK_ROWS_PER_ENDPOINT`, default 5; values above 50 are cut to 50).
