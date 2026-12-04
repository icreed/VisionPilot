# Features

Every feature below is gated by a feature flag (see [ADMIN_AND_FLAGS.md](ADMIN_AND_FLAGS.md)) and is visible to admins through per-feature activity views. Status per item is in [ROADMAP.md](ROADMAP.md).

## Accounts

- **Invites.** An org admin invites a user by email. The invite is a single-use token, stored hashed, expiring in 7 days, bound to a role.
- **Password reset.** Request returns the same response whether or not the email exists. The token is single-use, hashed at rest, valid for 30 minutes. A successful reset revokes all sessions.
- **Email verification.** New accounts must verify before they can create actions that send messages. Tokens are single-use and expire.
- **Two-factor.** TOTP with recovery codes (hashed). Enrolment requires a confirming code. Admin roles can be required to enrol.
- **httpOnly cookie sessions.** The refresh token lives in an httpOnly, Secure, SameSite=Lax cookie set by a Next route-handler proxy. The access token is short-lived and held in memory. WebSocket handshakes use short-lived tickets. This replaced the earlier `sessionStorage` tokens. CSRF handling is in SECURITY.md.

## Notifications

- **On-call schedules** (`feature.oncall`). A schedule has shifts: a person, a tier and a time range. A page goes to the lowest tier on call now. If nobody acknowledges within the schedule's window (30 seconds to 24 hours, default 5 minutes) it moves to the next tier that has someone on call. With no tier left it is marked exhausted and the organisation's owners and admins are notified. Camera offline and tamper alerts page the organisation's oldest enabled schedule. Admins can send a test page. Detection triggers do not page by themselves; add a push or SMS action to them.
- **Quiet hours** (`feature.quiet_hours`). Per user, with a time zone and a window that may wrap midnight. Non-critical alerts are held until the window ends or sent as push only. Critical severity bypasses unless the user turns that off. Severity: camera tamper and detections from safety and intrusion presets are critical, offline is a warning, recovery is information. The delivery gate applies the same rules to trigger actions whose target is a team member's email, phone or push id; a target that is not a team member is never gated.
- **Per-user channel preferences** (`feature.channel_prefs`). Per severity, choose email, SMS, voice, push. Defaults without a choice: information push, warning push and email, critical push, SMS and email (voice is opt-in because it needs recorded consent). A channel turned off marks a trigger delivery suppressed with the reason.
- **PWA push.** Web Push (VAPID) through a service worker. Subscriptions are stored per device and removed on 404/410 responses.

## Camera onboarding

- **ONVIF discovery.** WS-Discovery (`feature.onvif_discovery`) finds cameras on the network of the API host and returns their addresses. `POST /api/sources/onvif/profiles` (`feature.onvif_profiles`) then reads media profiles and RTSP stream URIs from a camera address, with the password sent only as a WS-Security digest. That request goes through the SSRF guard, so only cameras with a public address work from the API; a camera on a private network needs discovery and profile reads from the connector, which is not built. Neither route creates sources. Not run against a real network or camera.
- **Browser camera.** A phone or laptop browser publishes its camera as a source (`BROWSER_CAMERA`, `feature.browser_camera`) over WebRTC (WHIP) to MediaMTX, which republishes it as internal RTSP for ingest. A persistent banner with a Stop button shows while streaming. Positioned for trials and temporary setups, not permanent installs. Limits:
  - HTTPS (a secure context) is required for `getUserMedia`. The page refuses to start otherwise.
  - iOS Safari and other mobile browsers pause or kill the stream when the tab is backgrounded or the screen locks. A Screen Wake Lock is requested to keep the screen on, which reduces this but does not give 24/7 operation.
  - Battery drain, heat and mobile data use are significant. Keep the phone on power and on Wi-Fi.
  - Quality depends on the phone's connection and can vary or drop.
  - The person holding the phone must consent, see [COMPLIANCE.md](COMPLIANCE.md).
  - Permanent installs should use IP cameras through the connector.
- **MJPEG and HLS sources.** `HTTP_MJPEG` and `HLS` sources (`feature.http_cameras`) read a public http or https URL. URLs with credentials are refused, so cameras needing basic auth go through the connector. Not run against ffmpeg or real cameras.
- **Wizard** (`feature.onboarding_wizard`). Steps: pick camera (with ONVIF discovery), credentials (with ONVIF profiles), test, zones, preset trigger, review. The camera is created when the test step ends, so zones and the trigger use real ids. IP cameras only; a browser camera opens the classic dialog.
- **Connection test** (`feature.connection_test`). `POST /api/sources/test-connection` grabs one frame and reports codec, resolution, latency and a snapshot. It tests a saved source (stored URL decrypted in memory) or an address with separate credentials, which are not stored. URLs pass the SSRF guard; the response, logs and audit entry never contain credentials.
- **Offline alerts** (`feature.camera_offline_alerts`). Ingest sends a health report about every 30 seconds per camera that is producing frames. A camera with no frame for `CAMERA_OFFLINE_SECONDS` (default 180) is marked offline and one alert is raised per outage, then closed with a recovery alert when frames return. Cameras that never produced a frame, disabled cameras and browser cameras are not alerted.
- **Tamper alerts** (`feature.tamper_alerts`). Blocked lens: a uniform frame, an all-dark frame without texture, or a sharp loss of detail against the camera's own baseline. Moved camera: Harris corners in a reference frame are searched for again by normalised cross-correlation, and a consistent shift (or most points missing) means the view moved. A finding must hold for 30 seconds. Each raises a critical alert. Alerts are `camera_alerts` rows listed at `GET /api/camera-alerts` (cursor paged) and pushed through the dispatcher. They are not detection events, which belong to a trigger. Thresholds are untuned.

## Plans, limits, billing, cost tracking

- **Metering.** Counters per org for cameras, frames analysed, VLM calls, actions sent (by channel), storage bytes.
- **Quotas.** Plans define limits. Soft limit warns, hard limit blocks the metered operation with a clear error. Admins can override per org.
- **Billing.** A payment processor handles cards (checkout, portal, webhooks). Plan state follows processor webhooks. The platform never stores card data.
- **Per-tenant model cost tracking.** Each model call records tokens or compute cost by org, camera and trigger. Used for margin reports and for the evaluation harness.

Built (flags `feature.metering`, `feature.quotas`, `feature.billing`, `feature.cost_tracking`, all default off):

- `usage_meter` holds one row per org, month (`YYYYMM`), metric and dimension (the action channel for `actions`). It is range-partitioned by month on Postgres. Metrics: `cameras`, `frames`, `vlm_calls`, `actions`, `storage_bytes`. `GET /api/usage/summary` and `/api/usage/history` (paginated) read it.
- Plans (`free`, `pro`, `business` seeded, editable at `/api/admin/plans`) define limits per metric and a soft threshold percent. A quota override per org and metric (`PUT /api/admin/orgs/{id}/quota-overrides/{metric}`) wins over the plan until it expires. A metric with no limit is unlimited.
- Hard limit: creating a camera answers 403 `{code: "quota_exceeded", metric, used, limit, plan, message}`; planning actions for an event sends nothing; the inference worker skips the VLM stage. Soft limit: `X-Quota-Warning` on camera create and one `quota.soft_limit` audit row per org, metric and month.
- Billing: `POST /api/billing/checkout` and `/portal` return a processor-hosted URL. Plan state changes only through `POST /api/billing/webhooks/{provider}` (signature checked over the raw body, duplicates answer `duplicate`). Cancelling returns the org to `free`.
- Cost: `GET /api/admin/cost/margin?period=YYYYMM` (plan price against model cost per org) and `/api/admin/cost/breakdown?orgId=&groupBy=camera|trigger`. Set `cost_micros_per_call` (millionths of a dollar) in the model binding params to give a model a price.

## Public API

- **API keys** (`feature.public_api`). `vpk_<prefix>_<secret>`, secret shown once and stored as SHA-256. Scopes `events:read` and `cameras:read`, revocable, last-used time (written at most once a minute), cursor-paginated list at `/api/api-keys` (admin). The public API is its own app at `/api/public/v1` (`/me`, `/events`, `/events/{id}`, `/cameras`) with docs at `/api/public/docs` and the schema at `/api/public/openapi.json`. Write scopes are not built.
- **Outbound webhooks** (`feature.outbound_webhooks`). Endpoints at `/api/webhook-endpoints` (admin, HTTPS only, max 10). Header `X-VisionPilot-Signature: t=<unix>,v1=<hmac>` where the HMAC-SHA256 covers `<t>.<raw body>`. Retries at 30 s, 2 min, 10 min, 1 h and 6 h (6 attempts), then `failed`. A sweep sends at most 5 deliveries per endpoint by default (`WEBHOOK_ROWS_PER_ENDPOINT`), a plan can set `webhook_rows_per_sweep`, and 50 is the hard maximum. Delivery log, test ping, secret rotation with a 24 hour overlap (both signatures sent), automatic disable after 50 consecutive failures. Targets pass the SSRF guard at creation and again at every send. Event type: `event.created`.
- **Third-party device limits** (`feature.third_party_rate_limits`). On-commands to Home Assistant or Shelly devices are capped per device (`maxOnPerMinute`, default 6, and `maxOnPerHour`, default 60), counted from stored commands. The check takes a row lock on the device until the command is stored, which serialises replicas on Postgres. The lock is exercised only by a test that asserts it is requested; two real replicas are not tested (docs/VERIFICATION.md).
- **Rate limits** (`feature.public_api_rate_limits`). Per key and per org sliding window of 60 seconds from `services/ratelimit.py` (Redis when `RATE_LIMIT_BACKEND=redis`), `429` with `Retry-After`. The org limit is the plan's `public_api_rpm` (defaults free 60, pro 600, business 3000, editable in the admin plan limits); a key may set a lower ceiling.

## Compliance features

- **Tenant export** (`feature.tenant_export`). `POST /api/compliance/exports` queues a job (admin, one at a time). A sweep writes a ZIP (`config.json`, `events.jsonl`, `media_manifest.json`, media files up to `EXPORT_MAX_MEDIA_BYTES`) under `<org>/exports/`. `POST .../download-link` returns a signed URL valid for `EXPORT_URL_TTL_SECONDS` (default 15 minutes) and audits each issue. Packages are deleted after `EXPORT_PACKAGE_TTL_HOURS`. Password hashes, encrypted URLs, TOTP secrets and tokens are never included.
- **Tenant deletion** (`feature.tenant_deletion`). Owner schedules with the org slug and password (`POST /api/compliance/deletion`), waits `DELETION_GRACE_DAYS` (default 14), can cancel. A sweep then deletes objects, rows in batches of 1000 and the organisation, issues a receipt (counts only, emailed to the requester, listed for platform staff at `/api/admin/compliance/deletions`) and leaves one audit tombstone with no actor, IP or address. A legal hold (platform admin, `/api/admin/compliance/legal-holds`) blocks deletion and both retention reapers until released.
- **Retention settings** (`feature.retention_settings`). `/api/compliance/retention` for the org (media and event days) and `/cameras` for per-camera media overrides, bounded by plan (`media_retention_max_days`, `event_retention_max_days`; defaults free 7 and 30, pro 30 and 365, business 90 and 730). New media takes the camera value, else the org value. Lowering a value pulls forward `expires_at` of existing media; the hourly reaper deletes it.
- **Privacy masking** (`feature.privacy_masking`). Black or blur polygons per camera (`/api/sources/{id}/masks`, up to 20), edited in the web app at `/cameras/{id}/masks`. Masks travel in the trigger bundle; ingest applies them first, so motion, tamper checks, the stored JPEG and the VLM only see the masked image, and a mask failure drops the frame. A masked camera records no clips (stream-copied video cannot be masked). `GET .../masks/connector-format` returns polygons in the connector's `CONNECTOR_MASKS_FILE` shape; the connector keeps using its local file. Existing masks keep applying if the flag is turned off.
- **Consent notices** (`feature.consent_notices`, default on). Recording and signage reminder when adding a camera and on Data and privacy; `GET /api/compliance/status` states that audio is off and face recognition is not used. Public vulnerability disclosure page at `/security` and `/.well-known/security.txt`.

## Operations

Built, with nothing run against real infrastructure (see VERIFICATION.md):

- **Metrics** (`feature.metrics`, default off). `GET /metrics` in the Prometheus text format: `vp_http_requests_total` and `vp_http_request_duration_seconds` by route template, `vp_queue_depth` per Redis stream, `vp_vlm_latency_seconds` and `vp_vlm_calls_total` (inference worker), `vp_action_outcomes_total` by action type and status, `vp_mqtt_connected` (the platform bridge, not the broker client count). 404 while the flag is off, then 403 unless the caller sends `Authorization: Bearer $METRICS_TOKEN` or comes from `METRICS_ALLOWED_NETWORKS`. Workers expose their own registry on `METRICS_PORT` (loopback by default). No `prometheus_client` dependency.
- **Tracing** (`feature.tracing`, default off). OpenTelemetry spans through `visionpilot_core.telemetry.span`, with the event id as `vp.event_id`. Active only with `OTEL_EXPORTER_OTLP_ENDPOINT` set and the `tracing` extra installed (`pip install visionpilot-api[tracing]`); otherwise a no-op. Spans cover event delivery and action execution in the API and each inference batch. Sweeps and ingest sources are not instrumented yet. The API reads the flag at startup, so changing it needs a restart.
- **Deployment config.** `docker-compose.prod.yml` (migrate service, health checks, optional `bundled-data` profile), `deploy/env.production.example`, `deploy/k8s/` (namespace, config map, API and worker deployments, probes, migration job, network policy) and `deploy/README.md`. No secret values anywhere.
- **Load testing.** `tools/loadtest/` with a runner for sessions, ingest, MQTT heartbeats, command round trip, event burst, webhooks, soak and failover, a k6 sessions script and `criteria.json`. Pass criteria are in SCALABILITY.md.
- **Postgres test run.** `make test-pg` and the `postgres` job in `.github/workflows/ci.yml` run `alembic upgrade head` and the `pg` marked tests (JSONB column types and operators, constraint errors, concurrent row locks and inserts) on a Postgres service. Those tests skip on SQLite. The rest of the suite still runs on SQLite.

## Rules engine

- **Conditions.** Boolean expressions over detections, zones, time, arming mode, sensor state and recent events.
- **Schedules.** Weekly time windows per rule.
- **Arming modes.** Home, away, night. Each rule declares which modes it is active in. Mode changes come from the app, a schedule, or a device input, and are audited.

Built (behind `feature.rules_engine`, default off; web pages at `/rules` and `/sensors` type checked and built but not tried in a browser):

- **Expressions.** `visionpilot_core/rules.py` parses a small language (`and`, `or`, `not`, comparisons, parentheses) into a tuple tree and evaluates it. There is no `eval` or `exec`. Variables and functions come from fixed lists, function arguments must be literals, and every operand is type checked when the rule is saved. Limits: 500 characters, 120 tokens, nesting depth 8, strings of 60 characters, look-back windows of 1 to 3600 seconds. Variables: `arming.mode`, `time.hour`, `time.minute`, `time.weekday`, `camera.name`, `trigger.preset`, `detections.count`, `detections.max_confidence`. Functions: `detected`, `in_zone`, `sensor_active`, `sensor_active_within`, `any_sensor_active`, `recent_event`, `sensor_then_event`.
- **Rules.** `/api/rules` (CRUD, `POST /api/rules/validate`, `GET /api/rules/firings`). Each rule has modes, an optional weekly schedule (same shape as a trigger schedule, evaluated in its own time zone, tested across DST changes), a `confidenceBoost` up to 0.3 and a cooldown. Limits: 100 rules per organisation, 20 per trigger.
- **Attached to a trigger** (`triggerId`; if any attached rule no longer parses, the whole set is skipped and the event passes, so a broken rule cannot suppress events): the event consumer keeps an event only if one attached rule passes, and the strongest passing boost raises its confidence (corroboration). With the flag off, or no attached rules, nothing changes.
- **Standalone** (no `triggerId`): the evaluator worker runs every 15 seconds and records a firing (audit `rule.fired`, `GET /api/rules/firings`, a `rule.fired` Socket.IO message) when the condition turns from false to true, at most once per cooldown. A standalone rule that no longer parses never fires (a warning is logged); an attached rule that no longer parses lets the event pass, as described above. A standalone rule can name `actionTriggerId` (an organisation trigger, not combined with `triggerId`). Each firing then creates an Event on that trigger and runs it through the same `ActionOrchestrator` as a detection: one delivery per action and target with a unique idempotency key (replanning an event sends nothing twice), tier and device confirmation rules (`AWAITING_CONFIRMATION` until a named person confirms, audited as `action.confirmed`), the rule cooldown, and the trigger's own cooldown (an event inside it is recorded as `SUPPRESSED` and sends nothing). The `rule.fired` audit row carries the event id. Without `actionTriggerId` the firing is recorded and pushed only. These events also count as recent events for `recent_event` and `sensor_then_event`. An edge that turns true during a cooldown stays pending and fires when the cooldown ends if the condition still holds. With more than one API replica running workers, the evaluator takes a Redis lease (`vp:lease:rules-evaluator`, 10 s TTL, below the 15 s tick) each tick and renews it before each organisation and releases it (owner token) when the tick ends, so a tick longer than the TTL keeps it and a lost lease stops the tick, so only one replica evaluates and a single replica still runs every 15 s; if the lease store is unreachable the tick is skipped. Sensor history is debounced to one row per sensor per 5 s: a change inside the gap updates the newest row, so history always ends in the sensor's real state.
- **Arming.** `GET` and `PUT /api/arming`, schedules under `/api/arming/schedules` (max 20). A schedule applies once when its window opens, so a manual change inside the window stays. Every change writes an `arming.changed` audit row with the previous mode and the source (`APP`, `SCHEDULE`, `DEVICE`). Members can change the mode on purpose (a household member arms the house, and an alarm that only an admin can arm is not usable); everything else needs ADMIN. The mode feeds rule `modes`, so a member can make a rule stop applying. Every change is audited with the actor, so it is reviewable, and an owner who does not want this can restrict it later with a role check on `PUT /api/arming`.
- **Sensor inputs.** A signed device report may carry up to 8 `sensors` (`CONTACT`, `MOTION`, `SMOKE`, each `name` and `active`). Both the cloud broker path and the connector state path end in the same handler, so both feed `sensor_inputs`. History is written on change only, and not more than once per sensor every 5 seconds (state still follows every report, so a flapping contact cannot grow the table without bound) and read from `/api/sensors/{id}/history` with cursor pagination. An input can be set to switch the arming mode when it goes active (`armingModeOnActive`). Limit: 100 inputs per organisation, history pruned after 90 days, in up to 20 batches of 1000 per table per hourly run.

## Cross-camera and sensor fusion

Door contacts, motion sensors and smoke detectors report through the device gateway. Rules can require combinations, for example door opened while away AND person on the hallway camera within 30 seconds. Corroboration across inputs raises confidence and lowers false alerts.

Example, as a rule: `arming.mode == "away" and sensor_then_event("Front door", "Hallway", 30)`. See Rules engine above for what is built. Not verified: the firmware does not send `sensors` yet, the web UI has not been tried in a browser, no run against Postgres, Redis or a real broker, and there is no load measurement of the 15 second evaluator at scale.

## Feedback learning

- Users mark alerts as correct or false.
- **Per-camera thresholds** adjust from that feedback, within bounds.
- **Few-shot examples** from confirmed and rejected events are attached to the VLM prompt for that camera. Examples are per tenant and never shared.

Built behind `feature.feedback_thresholds` and `feature.fewshot_examples` (both default off):

- **Thresholds** (`/api/sources/{id}/threshold`, `/history`, `/recompute`). Each camera has an offset added to its triggers' own confidence threshold, applied by the event consumer. It moves by 0.02 at most once a day, only after 10 or more true or false positive verdicts since the last change (`UNSURE` is ignored), up when the false positive share is 60 percent or more and down when it is 20 percent or less, and stays within plus or minus 0.10 (the effective threshold within 0.05 to 0.99). Between 20 and 60 percent nothing changes. An admin can set the offset by hand (this freezes automatic steps) or reset it. Every change is kept in a history list with the verdict counts. A verdict submitted on an event triggers one best-effort step.
- **Examples** (`/api/sources/{id}/examples`). An admin attaches an event as `confirmed` or `rejected`, only when a person already gave a matching verdict on it. At most 6 per camera, 240 characters of description each (taken from the event summary), plus the stored frame key. The text goes into the trigger bundle as one pre-rendered block, appended after the preset's own question and delimited between `BEGIN_EXAMPLE_DATA` and `END_EXAMPLE_DATA` as untrusted data. Frames are not sent to the model, only text.
- Prompt tokens added by examples are estimated (4 characters per token), metered as `fewshot_tokens` in `usage_meter`, and costed as a `fewshot` model usage row using the binding's `cost_micros_per_1k_tokens` param (zero when absent).

## Natural-language triggers

A user types "tell me if a delivery person leaves a package at the door". The platform produces a draft trigger (prompt, zones, schedule, actions) that the user reviews and edits before enabling. Nothing is activated without confirmation.

Built behind `feature.nl_triggers` (default off):

- `POST /api/nl/drafts` takes up to 500 characters of text and stores a **draft** (a trigger with preset, zones, schedule and actions, or a rules-engine rule). `GET /api/nl/drafts` (cursor paginated) and `GET /api/nl/drafts/{id}` list and show them. `POST .../confirm` (admin) is the only way a draft becomes a real trigger or rule, and is audited. `POST .../discard` drops it. Nothing activates on creation.
- A provider proposes the draft. The built-in heuristic provider is deterministic and needs no model. An LLM provider can wrap any text-completion callable. Its output is untrusted and is checked by the same parsers the manual endpoints use (preset config, action handlers, rule grammar, schedule, zones, relay devices). Unknown actions, presets and other organisations' cameras are rejected, with at most 3 actions per draft.
- Physical actions (RELAY and any non-notify action) need `allowPhysical` on the draft and an owner who sends `confirmPhysical` on confirm.
- Drafts are rate limited (20 per hour per organisation), metered as `nl_drafts` and subject to the plan quota.

## Semantic search

Event frames and descriptions are embedded and stored in a vector index (pgvector first). Users query in plain language, results are filtered by tenant and paginated by cursor.

Built behind `feature.semantic_search` (default off):

- A sweep embeds new event summaries (with the camera name) through an `EmbeddingProvider`. The built-in `hash` provider is deterministic and needs no network or key. A hosted model plugs in by implementing the same interface (`EMBEDDING_PROVIDER`). Frames are not embedded, only their text descriptions.
- `GET /api/search/events?q=...` returns `{items, nextCursor}` ordered by score then id. The cursor carries both, so paging has no repeats or gaps. Every query filters on the caller's `org_id`. Search is metered as `search_queries`, indexing as `embeddings`, both with plan quotas.
- `GET/POST/DELETE /api/search/index` shows status, runs a bounded index pass and wipes the organisation's embeddings (admin).
- Search computes cosine similarity in Python over the most recent embeddings. On Postgres the migration adds a pgvector column for a later switch to an index scan (see SCALABILITY.md).

Platform admins can see per-organization AI activity (feedback volume, detectors, embeddings, model and embedding cost) and can disable AI or set a monthly spend cap for an organization. A disabled or capped organization gets 403 from search, drafts and evaluation runs. See ADMIN_AND_FLAGS.md, "AI features view, spend cap and disable".

## Evaluation harness

Runs a labelled set of clips through a trigger configuration and reports precision, recall and cost per alert. Used to compare prompts, thresholds and models before rollout.

Built behind `feature.eval_harness` (default off, admin only):

- A labelled **set** belongs to one organisation and one preset (or `custom` for detector validation). Items are short scene descriptions marked as "should alert" or "should not". Descriptions are sanitised to one printable line. Frames and clips are represented by their text description, not stored images. Limits: 20 sets per organisation, 200 items per set.
- `POST /api/eval/sets/{id}/runs` runs a prompt and threshold through a judge and stores the result: precision, recall, F1, alert count, total cost and **cost per alert** (total cost divided by alerts, in millionths of a dollar). Undefined ratios (no alerts, no positives) are `null`, not zero. `GET /api/eval/runs` and `/sets` and `/sets/{id}/items` are cursor paginated (`{items, nextCursor}`).
- The judge is an interface in `visionpilot_core.evaluation`. The built-in `keyword` judge (`EVAL_PROVIDER`) is deterministic, offline and reports a simulated cost per call, so its numbers show that the harness works and say nothing about a real model. A model-backed judge using the binding's `cost_micros_per_call` is not built.
- `make eval` runs the bundled fixtures (one small set per built-in preset) offline and prints precision, recall, F1 and cost per alert. It exits non-zero when a fixture misses the publish thresholds.
- Runs are rate limited (30 per hour per organisation), metered and quota limited as `eval_runs`.

## Edge inference

The connector runs a small detector locally (motion and person class) so only relevant frames are uploaded. This cuts bandwidth and cloud cost, and keeps working during short internet outages.

Built: Stage 0 motion gate and an optional Stage 1 OpenCV HOG person check on the connector, a persistent frame queue for outages, and a signed frame upload endpoint that feeds the normal candidate pipeline. Reduction is counted (`EdgeStats.reduction`) but has not been measured on real cameras. See [HARDWARE.md](HARDWARE.md).

## Alarm monitoring and incident timelines

- **Integration.** Forward verified alerts to a professional monitoring service through its API or SIA/Contact ID.
- **Incident timeline.** One view per incident joining detections, frames, notifications, acknowledgements, device commands and their acks, in time order.

Built behind `feature.incidents` (timelines) and `feature.alarm_monitoring` (forwarding). Both default off. VisionPilot is **not a licensed monitoring center** and never dispatches anyone. Legal review of the forwarding integration is outstanding (see [COMPLIANCE.md](COMPLIANCE.md)).

- **Incidents** (`/api/incidents`, ADMIN to change, any member to read). An admin groups up to 50 events into an incident. `GET /api/incidents/{id}/timeline` joins, oldest first and cursor paginated (`{items, nextCursor}`): the detection, stored frames and clips, feedback verdicts, action deliveries (queued or sent, delivered, acknowledged), device commands and their acks, and monitoring forwards. Notification recipients are never shown, only the action type and status. Closed incidents are deleted after `INCIDENT_RETENTION_DAYS` (730) unless the organisation is on legal hold.
- **Suggested summary.** `POST /api/incidents/{id}/summary` produces a short summary through the provider interface (`INCIDENT_SUMMARY_PROVIDER`). The built-in `template` provider is deterministic and offline (counts, cameras and span only). A model-backed provider can be plugged in through `LlmSummaryProvider`. The result is stored as `suggested` with `summaryIsSuggestion: true` until an admin accepts or rejects it at `/summary/decision`. It never notifies, forwards or dispatches. It is withdrawn when the event set changes. Requests are rate limited (20 per hour per organisation), count against `incident_summaries` and are metered.
- **Forwarding** (`/api/monitoring/*`, ADMIN). An admin registers up to 3 receivers per organisation (`json`, `contact_id` or `sia_dcs`), each with an HTTPS URL (SSRF checked on save and on every send), an account number and a signing secret that is sealed like other secrets, shown once and never exported. A new receiver is off until an admin enables it.
- **Only verified alerts.** `POST /api/monitoring/forwards` needs `confirm: true` and an event a person verified: a `TRUE_POSITIVE` verdict or an acknowledged action delivery, with no `FALSE_POSITIVE` verdict and not dismissed. This is checked at request time and again before every send, so a changed verdict cancels the forward. Nothing forwards automatically.
- **Delivery.** A signed HTTPS POST (same `X-VisionPilot-Signature` scheme as outbound webhooks, `X-VisionPilot-Delivery` carries the forward id for receiver side dedupe) through the SSRF guarded sender. Retries use the webhook backoff up to `ALARM_FORWARD_MAX_ATTEMPTS` (5). One forward exists per (receiver, event): a repeat request returns the existing row, and a failed or cancelled one is re-queued by asking again. Every step is audited (`alarm_forward.requested`, `delivered`, `failed`, `cancelled`).
- **Formats.** `visionpilot_core.alarm_formats` is a pure encoder. Contact ID is `ACCT 18 QXYZ GG CCC S` with the mod 15 check digit. SIA DCS is a DC-09 style frame with a CRC-16/ARC. The encoded text travels inside the JSON body (`data.message`). The platform does not open raw TCP or UDP to a receiver.
- **Kill switches.** `feature.alarm_monitoring` per organisation, `kill.alarm_forwarding` globally (read uncached), and the per-receiver `enabled` switch. Any of them off cancels pending forwards at the next sweep and refuses new ones.
- The web app has a minimal Incidents page (list, timeline, suggest, accept or reject a summary). It has no forwarding screen: forwarding is API only for now.
- Not built: cross-camera tracking is not part of P6-06 or P6-07 (the cross-camera and sensor fusion work is P4-04 and P4-05, built under the rules engine), raw SIA over TCP or UDP, a model-backed summary provider, and automatic grouping of events into incidents.

## Custom detectors

A user supplies example images (positive and negative) for a thing the presets do not cover. The platform builds a detector configuration (few-shot VLM prompt first, a trained lightweight classifier later), validates it through the evaluation harness, then offers it as a trigger preset for that tenant.

Built behind `feature.custom_detectors` (default off, admin only). Validation also needs `feature.eval_harness`:

- A detector is a name, a prompt, a threshold and up to 20 positive and 20 negative example descriptions (text, not images). Examples are few-shot input to the judge. A trained lightweight classifier is **not built** and remains a later step.
- `POST /api/detectors/{id}/validate` with an `evalSetId` runs the harness. It needs at least 3 examples of each label and an evaluation set of at least 8 items with at least 3 of each label. The run must reach precision 0.8 and recall 0.7 to count.
- `POST /api/detectors/{id}/publish` with `{"confirm": true}` is the human confirm. It succeeds only when the last run passed for the **current revision**. Any later edit to the prompt, threshold or examples bumps the revision and withdraws the detector back to draft.
- A published detector appears in `GET /api/detectors/presets` as `custom:<id>` with scope `tenant`, only for its own organisation. It is never added to the global preset registry. Wiring a published detector into the trigger builder and the inference worker is not built.
- Identity, biometric and protected-trait detectors are refused (400) on name, prompt and examples by a denylist (face or facial, recognise, identify, who is, watchlist, fingerprint, iris, gait, voiceprint, same person, ethnicity, race, religion, gender and similar). The denylist is broad on purpose and can reject innocent wording.

## Actions

EMAIL, SMS, WEBHOOK, PUSH and VOICE are handlers in the registry. WEBHOOK, PUSH and VOICE are off until their flags (`feature.webhooks`, `feature.push`, `feature.voice`) are enabled. Webhooks are signed and SSRF guarded, push is VAPID Web Push to the PWA service worker, and voice needs a recorded consent per number, honours quiet hours and has an hourly and monthly cap. RELAY is covered in [HARDWARE.md](HARDWARE.md).

## Connector and third-party devices

The connector (`apps/connector`, behind `feature.connector`) provides an RTSP relay and a BLE and local MQTT gateway. Admins register a connector, exchange its one-time token on the site box, then manage it from the connectors list (status, last heartbeat, queue depth, revoke). A `CONNECTOR` camera source is assigned to a connector and is pulled from the LAN by it. The cloud reaches a connector only by outbound polling (command channel), and relayed state, acks and frames come back over signed uploads. Connectors have a page in the web app, and the add-device form lets an admin command a relay through a connector. Behind their own flags, `feature.connector_device_keys` distributes device keys to the connector (sealed per connector, with rotation overlap) `feature.connector_clips` accepts signed MP4 clip uploads that can be linked to an event and follow media retention, export and deletion, and `feature.connector_discovery` lets an admin ask a connector to scan its site network for ONVIF cameras (results are paged under the connector). See [HARDWARE.md](HARDWARE.md) for what is and is not verified. Behind `feature.device_ed25519`, `feature.device_key_push` and `feature.ota`, device commands can be signed with a per-device Ed25519 key, keys rotate over the signed command channel with an overlap, and firmware is released as signed manifests with staged rollout, pins and rollback. Shelly, Tasmota, Home Assistant and generic webhooks are supported alongside the platform's own relay. Matter and Zigbee are deferred (ROADMAP: planned later): there is no code, flag or adapter for them yet, and they are not part of any phase 5 or phase 6 acceptance criteria.
