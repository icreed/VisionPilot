# Features

Every feature below is gated by a feature flag (see [ADMIN_AND_FLAGS.md](ADMIN_AND_FLAGS.md)) and is visible to admins through per-feature activity views. Status per item is in [ROADMAP.md](ROADMAP.md).

## Accounts

- **Invites.** An org admin invites a user by email. The invite is a single-use token, stored hashed, expiring in 7 days, bound to a role.
- **Password reset.** Request returns the same response whether or not the email exists. The token is single-use, hashed at rest, valid for 30 minutes. A successful reset revokes all sessions.
- **Email verification.** New accounts must verify before they can create actions that send messages. Tokens are single-use and expire.
- **Two-factor.** TOTP with recovery codes (hashed). Enrolment requires a confirming code. Admin roles can be required to enrol.
- **httpOnly cookie sessions.** The refresh token lives in an httpOnly, Secure, SameSite=Lax cookie set by a Next route-handler proxy. The access token is short-lived and held in memory. WebSocket handshakes use short-lived tickets. This replaces the current `sessionStorage` tokens. CSRF handling is in SECURITY.md.

## Notifications

- **On-call schedules.** Rotations with time ranges and escalation: if the first person does not acknowledge within a set time, the next is notified.
- **Quiet hours.** Per user. Non-critical alerts are held or downgraded to push only. Critical severity can bypass if the user allows it.
- **Per-user channel preferences.** Per severity, choose email, SMS, voice, push.
- **PWA push.** Web Push (VAPID) through a service worker. Subscriptions are stored per device and removed on 404/410 responses.

## Camera onboarding

- **ONVIF discovery.** WS-Discovery (`feature.onvif_discovery`) finds cameras on the network of the API host and returns their addresses. It does not read profiles or stream URIs, and it does not create sources. Discovery from the connector, profiles and stream URIs are planned. Multicast discovery has not been run on a real network.
- **Browser camera.** A phone or laptop browser publishes its camera as a source (`BROWSER_CAMERA`, `feature.browser_camera`) over WebRTC (WHIP) to MediaMTX, which republishes it as internal RTSP for ingest. A persistent banner with a Stop button shows while streaming. Positioned for trials and temporary setups, not permanent installs. Limits:
  - HTTPS (a secure context) is required for `getUserMedia`. The page refuses to start otherwise.
  - iOS Safari and other mobile browsers pause or kill the stream when the tab is backgrounded or the screen locks. A Screen Wake Lock is requested to keep the screen on, which reduces this but does not give 24/7 operation.
  - Battery drain, heat and mobile data use are significant. Keep the phone on power and on Wi-Fi.
  - Quality depends on the phone's connection and can vary or drop.
  - The person holding the phone must consent, see [COMPLIANCE.md](COMPLIANCE.md).
  - Permanent installs should use IP cameras through the connector.
- **MJPEG and HLS sources.** `HTTP_MJPEG` and `HLS` sources (`feature.http_cameras`) read a public http or https URL. URLs with credentials are refused, so cameras needing basic auth go through the connector. Not run against ffmpeg or real cameras.
- **Wizard.** Steps: pick camera, enter credentials, test, choose zones, choose preset trigger, review.
- **Connection test.** Grabs a frame and reports codec, resolution, latency and a snapshot. Credentials are stored encrypted. URLs pass SSRF checks.
- **Tamper and offline alerts.** Offline when no frames arrive within a threshold. Blocked lens detected by sudden loss of image variance or an all-dark or all-uniform frame. Moved camera detected by a feature-match shift against a reference frame. Each produces an event and notification.

## Plans, limits, billing, cost tracking

- **Metering.** Counters per org for cameras, frames analysed, VLM calls, actions sent (by channel), storage bytes.
- **Quotas.** Plans define limits. Soft limit warns, hard limit blocks the metered operation with a clear error. Admins can override per org.
- **Billing.** A payment processor handles cards (checkout, portal, webhooks). Plan state follows processor webhooks. The platform never stores card data.
- **Per-tenant model cost tracking.** Each model call records tokens or compute cost by org, camera and trigger. Used for margin reports and for the evaluation harness.

## Public API

- **API keys.** Prefix plus secret, secret shown once and stored hashed. Scoped (read, write, per resource), revocable, with last-used time.
- **Outbound webhooks.** Signed with HMAC-SHA256 over timestamp and body, retried with backoff, delivery log, secret rotation. Targets pass SSRF checks.
- **Rate limits.** Per key and per org, token bucket in Redis, with `429` and `Retry-After`. Limits depend on plan.

## Compliance features

- **Tenant export.** Async job that packages events, configuration and media into an archive, delivered through a time-limited signed URL.
- **Tenant deletion.** Grace period, then hard delete of database rows and objects, with a deletion receipt. The audit log keeps a tombstone without personal data.
- **Retention settings UI.** Per org and per camera retention, bounded by plan. The reaper applies it.
- **Privacy masking.** Polygon blur or black zones applied before frames leave the connector or ingest, so masked regions never reach the VLM or storage.

## Operations

- **Metrics.** Prometheus endpoint (request rate and latency, queue depth, VLM latency, action outcomes, MQTT connections).
- **Tracing.** OpenTelemetry across API, ingest, inference and workers, with the event id as a trace attribute.
- **Deployment config.** Production compose or Kubernetes manifests, environment templates, health and readiness probes, migration job.
- **Load testing.** Scripted scenarios, see SCALABILITY.md.
- **Postgres test run.** CI job runs the suite against real Postgres to cover JSONB, CHECK constraints and concurrent transactions.

## Rules engine

- **Conditions.** Boolean expressions over detections, zones, time, arming mode, sensor state and recent events.
- **Schedules.** Weekly time windows per rule.
- **Arming modes.** Home, away, night. Each rule declares which modes it is active in. Mode changes come from the app, a schedule, or a device input, and are audited.

## Cross-camera and sensor fusion

Door contacts, motion sensors and smoke detectors report through the device gateway. Rules can require combinations, for example door opened while away AND person on the hallway camera within 30 seconds. Corroboration across inputs raises confidence and lowers false alerts.

## Feedback learning

- Users mark alerts as correct or false.
- **Per-camera thresholds** adjust from that feedback, within bounds.
- **Few-shot examples** from confirmed and rejected events are attached to the VLM prompt for that camera. Examples are per tenant and never shared.

## Natural-language triggers

A user types "tell me if a delivery person leaves a package at the door". The platform produces a draft trigger (prompt, zones, schedule, actions) that the user reviews and edits before enabling. Nothing is activated without confirmation.

## Semantic search

Event frames and descriptions are embedded and stored in a vector index (pgvector first). Users query in plain language, results are filtered by tenant and paginated by cursor.

## Evaluation harness

Runs a labelled set of clips through a trigger configuration and reports precision, recall and cost per alert. Used to compare prompts, thresholds and models before rollout.

## Edge inference

The connector runs a small detector locally (motion and person class) so only relevant frames are uploaded. This cuts bandwidth and cloud cost, and keeps working during short internet outages.

Built: Stage 0 motion gate and an optional Stage 1 OpenCV HOG person check on the connector, a persistent frame queue for outages, and a signed frame upload endpoint that feeds the normal candidate pipeline. Reduction is counted (`EdgeStats.reduction`) but has not been measured on real cameras. See [HARDWARE.md](HARDWARE.md).

## Alarm monitoring and incident timelines

- **Integration.** Forward verified alerts to a professional monitoring service through its API or SIA/Contact ID.
- **Incident timeline.** One view per incident joining detections, frames, notifications, acknowledgements, device commands and their acks, in time order.

## Custom detectors

A user supplies example images (positive and negative) for a thing the presets do not cover. The platform builds a detector configuration (few-shot VLM prompt first, a trained lightweight classifier later), validates it through the evaluation harness, then offers it as a trigger preset for that tenant.

## Actions

EMAIL, SMS, WEBHOOK, PUSH and VOICE are handlers in the registry. WEBHOOK, PUSH and VOICE are off until their flags (`feature.webhooks`, `feature.push`, `feature.voice`) are enabled. Webhooks are signed and SSRF guarded, push is VAPID Web Push to the PWA service worker, and voice needs a recorded consent per number, honours quiet hours and has an hourly and monthly cap. RELAY is covered in [HARDWARE.md](HARDWARE.md).

## Connector and third-party devices

The connector (`apps/connector`, behind `feature.connector`) provides an RTSP relay and a BLE and local MQTT gateway. Admins register a connector, exchange its one-time token on the site box, then manage it from the connectors list (status, last heartbeat, queue depth, revoke). A `CONNECTOR` camera source is assigned to a connector and is pulled from the LAN by it. The cloud reaches a connector only by outbound polling (command channel), and relayed state, acks and frames come back over signed uploads. Connectors have a page in the web app. See [HARDWARE.md](HARDWARE.md) for what is and is not verified. Shelly, Tasmota, Home Assistant and generic webhooks are supported alongside the platform's own relay. Matter and Zigbee come later.
