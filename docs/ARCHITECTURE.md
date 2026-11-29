# VisionPilot, Architecture

AI-powered surveillance monitoring. Users connect existing cameras, define **Triggers**
(a preset detection rule + optional freeform context), and attach **Trigger Actions**
that fire on a positive match.

---

## 1. Decisions locked for MVP

| Decision | Choice | Why |
|---|---|---|
| Camera hardware | None shipped. Existing RTSP/ONVIF only | Meets installed base where it already is |
| Inference location | 100% cloud | Fastest path to MVP; no appliance logistics |
| Target scale | 100–1,000 concurrent cameras | Sizes the cascade + GPU fleet |
| Monorepo | Makefile + pnpm (frontend only) | Turborepo earned its place with five TS packages; with one it was overhead |
| Control plane | **FastAPI** | One language with the workers; see §Where the logic lives |
| Web | Next.js 15 App Router, one app, RBAC route groups | One deploy for user + admin in MVP |
| Realtime | `python-socketio` | Wire-compatible with the existing `socket.io-client` |
| Inference | Python workers (Ultralytics + hosted VLMs) | ML ecosystem is Python |
| ORM | SQLAlchemy 2.0 async + Alembic | Mature async Python ORM; replaced Prisma with the API |
| Database | PostgreSQL | Same as MyIDx |
| Queue / bus | Redis Streams (consumer groups) | One dependency serves TS + Python |
| Media storage | S3-compatible, **Cloudflare R2** in prod | Zero egress fees; video egress would dominate an S3 bill |
| Control plane hosting | Railway | Existing footprint |
| GPU hosting | Modal / RunPod / Fly GPU | **Railway has no GPUs** |

### First slice (this build)

One camera source → three presets (`person_in_zone`, `loitering`, `fall_detected`)
→ two actions (`email`, `sms`) → live event feed with thumbnail + clip.

---

## 2. The cost cascade

This is the core constraint, not an optimization. One 15fps camera produces
~39M frames/month. Running a VLM on every frame costs tens of thousands of dollars
**per camera per month**. So every frame must pass progressively more expensive gates:

```
Stage 0  motion / frame diff     ingest worker, CPU, ~0.3ms   drops ~90-97% of frames
Stage 1  object detect (YOLO11)  GPU, ~3ms                    "is there a person at all?"
Stage 2  specialist (pose)       GPU, ~8ms, only on S1 hit     fall detection
Stage 3  VLM + Add Context       hosted API, ~1.5s, rare       the differentiated judgement
```

Sampling is adaptive: baseline `INGEST_SAMPLE_FPS=3`, bursting to
`INGEST_BURST_FPS=10` for a few seconds after a Stage 1 hit. Three fps is sufficient
for all three MVP presets and cuts decode cost 5x versus full framerate.

**Fleet sizing at 1,000 cameras.** 1,000 × 3fps = 3,000 fps arriving at Stage 0.
Motion gating typically passes 3–10%, leaving 90–300 fps into Stage 1. A single L4
runs YOLO11n batched at >500 fps, so **2–4 GPUs** cover the fleet with headroom.
Stage 3 is the variable cost and is controlled by `cooldownSeconds` per trigger plus
the Stage 1/2 gates, budget it per-tenant and alarm on it.

Never let Stage 3 be reachable without a Stage 1 gate. That is the single change that
turns this from unsellable to profitable.

### On pre-training / fine-tuning

Ship on general models with per-preset engineered prompts. Fine-tuning at launch is
not possible, there is no data yet. Every event and every piece of user feedback
(`Feedback` table, false-positive marking) is captured from day one as the training
corpus. Because presets bind to models through `ModelBinding` rows, promoting a preset
to a fine-tuned checkpoint later is a config change, not a rewrite.

---

## 3. Reaching cameras behind NAT

A cloud worker cannot dial `rtsp://192.168.1.64`. Ingest is therefore written against
a `StreamSource` abstraction with three implementations:

| Kind | How | Use |
|---|---|---|
| `RTSP_DIRECT` | Cloud worker dials a reachable RTSP/RTSPS URL | Dev, and NVRs with a WAN endpoint |
| `CONNECTOR` | Small Docker container on customer LAN; pulls local RTSP, relays out over TLS. **No ML.** | The realistic default for MVP |
| `EDGE_AGENT` | Connector + local Stage 0/1, uploads only candidates | Phase 2; large sites, bandwidth savings |

`CONNECTOR` sources need `feature.connector` and a `connector_id`. Cloud ingest never gets a bundle for them: the stream URL (a LAN address, possibly with credentials) is returned only in the signed heartbeat reply to the owning connector, and the connector pulls the camera locally. The cloud side that receives frames the connector selects is not built.

Only `RTSP_DIRECT` is wired in this build (`docker-compose` ships a synthetic RTSP
camera so the pipeline runs with zero hardware). The connector is a deployment
artifact, not a new pipeline, it terminates at the same Redis stream contract.

### Camera source kinds added after the first slice

| Kind | Input | Flag |
|---|---|---|
| `BROWSER_CAMERA` | Phone or laptop camera, WebRTC (WHIP) to MediaMTX, republished as internal RTSP | `feature.browser_camera` |
| `HTTP_MJPEG` | Multipart MJPEG over public http(s) | `feature.http_cameras` |
| `HLS` | HLS playlist over public http(s) | `feature.http_cameras` |

ONVIF WS-Discovery (`feature.onvif_discovery`) finds cameras on the API host's network and
returns their addresses. It does not create sources by itself. Profiles and stream URIs are read with
`POST /api/sources/onvif/profiles` (`feature.onvif_profiles`) for cameras with a public address.

Camera health: ingest publishes a `CameraHealthReport` to `vp:cameras:health` about every 30 seconds
per camera (newest frame time and confirmed tamper findings). `CameraHealthConsumer` records
`last_frame_at` and opens or closes tamper alerts; a minute sweep raises offline and recovery alerts.
All of it ends in `Dispatcher`, which honours per-user channel choices and quiet hours, or in an
on-call page when `feature.oncall` is on.

#### Browser camera: why MediaMTX

The browser can only publish WebRTC. Ingest reads RTSP through ffmpeg. Something has to
convert, and the choice is where.

| Option | Verdict |
|---|---|
| **MediaMTX** (chosen) | One Go binary. Accepts WHIP, serves RTSP, and calls an HTTP hook to authorise every publish and read, so the API stays the only authority. The ingest worker needs no new code: the source stores an internal RTSP URL. Cost: one more service to run and patch. |
| LiveKit | A full SFU with rooms, its own token system and egress. Built for many participants. We have one publisher and one reader, so most of it would be unused, and its token model would duplicate ours. |
| Janus / mediasoup | Capable, but need a custom signalling layer and glue to get RTSP out. More code to write and secure than the problem warrants. |
| aiortc inside the API or ingest | No extra service, but video decoding and WebRTC state would run in the API or in every worker. Harder to scale and to isolate. |

Flow: the admin creates the source (the API stores `rtsp://ingest:<pw>@mediamtx:8554/<source_id>`
encrypted). The browser calls `POST /api/sources/{id}/publish-token` for a random token
(stored hashed, valid 60 s, single use), then POSTs its SDP offer to
`<MEDIAMTX_WHIP_URL>/<source_id>/whip` with the token as a Bearer credential. MediaMTX asks
`POST /api/media/auth?secret=...`. The API consumes the token with one conditional UPDATE, so
only one request can win. Follow-up WHIP requests from the same address within 30 s are
accepted, since a session sends more than one request. Reads are allowed only for the ingest
user over RTSP. `POST /api/sources/{id}/stop-publish` revokes the token and asks MediaMTX to
drop the session. The web app shows a persistent banner with a Stop button, requests a Screen
Wake Lock, and refuses to start outside a secure context.

Verified by automated tests: token single use, expiry, replacement, flag gating, org
isolation, hook decisions, URL rules, ONVIF parsing, ffmpeg argument building.

**Not verified** (no Docker, MediaMTX, ffmpeg or camera hardware were available): the real
MediaMTX config keys and hook payload for your pinned version (in particular whether a WHIP
Bearer token arrives as `token` or `password`; the hook accepts either), WHIP negotiation from
real browsers, the kick call, ffmpeg reading the `mpjpeg` and `hls` inputs, multicast
discovery on a real network, and the Wake Lock and banner behaviour on devices.

Limits: HLS and MJPEG URLs are checked against private ranges at creation, and ffmpeg fetches
them through a loopback egress proxy that repeats the check at connect time. Not verified
against a real ffmpeg build; see `docs/SECURITY.md`. Credentials in MJPEG or HLS URLs are not accepted, so cameras
that need basic auth must go through the connector.

---

## 4. Components

```
┌──────────────── customer LAN ────────────────┐
│  IP cameras ──RTSP──> [connector]            │   (relay only, no inference)
└────────────────────┬─────────────────────────┘
                     │ TLS
┌────────────────────▼──────────────────────────────────────────────┐
│ apps/ingest (Python)                                              │
│   decode · Stage 0 motion · adaptive sampling                     │
│   30s on-disk ring buffer  →  clip extraction T-5s..T+5s          │
│   uploads frames/clips to S3 · publishes vp:candidates            │
├───────────────────────────────────────────────────────────────────┤
│ apps/inference (Python, GPU)                                      │
│   Stage 1 detect · Stage 2 pose · Stage 3 VLM                     │
│   ModelRouter resolves preset → ModelBinding                      │
│   publishes vp:events                                             │
├───────────────────────────────────────────────────────────────────┤
│ apps/api (FastAPI)                                                 │
│   auth · sources · zones · triggers · events · admin bindings     │
│   EventConsumer → cooldown/dedup → ActionOrchestrator             │
│   WebSocket gateway for live feed                                 │
├───────────────────────────────────────────────────────────────────┤
│ Postgres · Redis Streams · S3/R2                                  │
└───────────────────────────────────────────────────────────────────┘
                     │
              apps/web (Next.js)
```

### Redis Stream contract

| Stream | Producer → Consumer | Payload |
|---|---|---|
| `vp:candidates` | ingest → inference | `CandidateFrame`, sourceId, capturedAtMs, frameKey, motionScore, triggerIds |
| `vp:events` | inference → api | `InferenceResult`, **raw** detections / poses / VLM verdict, no decision |
| `vp:clips:requests` | api → ingest | `ClipRequest`, eventId, centerMs, pre/post seconds, storageKey |
| `vp:clips:ready` | ingest → api | `ClipReady`, eventId, storageKey, durationMs |
| `vp:sources:control` | api → ingest, api | `SourceControl`, UPSERT / REMOVE / RELOAD_TRIGGERS |

Plus one cached key, `vp:bundle:{sourceId}`, holding a `TriggerBundle`: the stream
URL, sampling rates, and every enabled trigger with its zones, schedule, and
**precomputed inference plan**.

Contracts are declared once in `packages/core/visionpilot_core/contracts.py` and
imported by every producer and consumer. Both sides validate on read, so a rolling
deploy surfaces a mismatch as one clear validation error rather than silent data loss.

### Where the logic lives

Everything shared lives in `packages/core`, imported directly by the API and by both
workers. A detection rule therefore exists exactly once and cannot drift from itself.

- **`core.presets`**, `build_plan` decides which stages run; `interpret` reads raw
  stage output and decides matched / confidence / summary.
- **`core.actions`**, what happens on a match, and at which consequence tier.
- **`core.contracts`**, the Redis Streams payloads, as plain Pydantic models.

A new preset is one module appended to `PRESET_LIST`. No API change, no frontend
change, no worker change.

#### Why this was harder before

The first cut had a TypeScript API. Keeping rules in one place meant computing plans
in TypeScript and shipping them to Python across a wire contract, with Pydantic models
mirroring Zod schemas and a 494-line suite whose sole job was catching drift between
them, roughly 1,500 lines of pure overhead.

Moving the API to FastAPI deleted all of it. The plan is *still* precomputed into the
cached bundle, but now for the honest reason: at 1,000 cameras and 3fps, workers should
not issue thousands of config reads per second for data that changes a few times a day.

---

## 5. Pre-roll buffer

By the time a detection fires, the interesting moment has already passed. Ingest keeps
a rolling `RING_BUFFER_SECONDS=30` window of encoded segments on disk per source. A
`ClipRequest` for timestamp *T* is muxed from *T−5s* to *T+5s*, so alert clips show the
approach, not the aftermath. This is cheap to build now and expensive to retrofit -
clip quality is the most visible part of the product.

---

## 6. The two registries

Extensibility lives in two registries. Adding capability means adding one file.

### DetectorPreset (`core.presets`)

```python
class DetectorPreset(ABC):
    id: ClassVar[str]  # 'loitering', persisted, never renamed
    label: ClassVar[str]  # user-facing
    capability: ClassVar[Capability]  # which model class can serve it
    supports_context: ClassVar[bool]  # does "Add Context" apply?
    zone_requirement: ClassVar[ZoneRequirement]
    config_model: ClassVar[type[BaseModel]]  # the UI form is generated from this

    def build_plan(self, config, context_prompt) -> InferencePlan: ...
    async def interpret(self, ctx: PresetContext) -> PresetVerdict: ...
```

### ActionHandler (`core.actions`)

```python
class ActionHandler(ABC):
    type: ClassVar[ActionType]  # EMAIL | SMS | RELAY | ...
    tier: ClassVar[ActionTier]  # NOTIFY | PHYSICAL | HIGH_CONSEQUENCE
    config_model: ClassVar[type[BaseModel]]

    def resolve_targets(self, config) -> list[str]: ...
    async def execute(self, ctx, config, target, *, dry_run) -> ActionResult: ...
```

The web trigger builder renders each action's config form **from `configSchema`**, so a
new action type needs no UI work. Same for preset config.

### Model routing and white-labelling

Users never see a model name. `ModelBinding` rows map
`presetId + capability → provider + modelRef + params`, editable only by platform
admins. Every user-facing surface says *"VisionPilot AI"*. This gives you per-preset
A/B testing, staged rollout, and provider failover for free.

---

## 7. Action reliability

Non-negotiables, all implemented in `ActionOrchestrator`:

- **Cooldown**, per-trigger `cooldownSeconds`, enforced in Redis before any action runs.
  Without it, one loiterer generates hundreds of SMS.
- **Dedup**, `idempotencyKey = hash(triggerId, actionId, eventWindow)`; retries cannot
  double-send.
- **Retry**, exponential backoff, capped attempts, terminal `FAILED` recorded per
  delivery.
- **Ack + escalation**, recipients acknowledge; unacked alerts escalate to the next
  recipient or channel after a configured interval.
- **Fan-out**, one action holds many recipients; each gets its own `ActionDelivery` row
  so partial failure is visible.

---

## 8. Safety and legal constraints

These are design constraints, not preferences. They shape the schema.

**Action tiering.** `ActionHandler.tier` gates execution:

- `NOTIFY`, messages. Fires automatically.
- `PHYSICAL`, relays, sirens, gates. Fires automatically, **fail-safe defaults**: loss
  of connectivity or power returns to the safe state.
- `HIGH_CONSEQUENCE`, anything hard to reverse. **Requires human confirmation in-app
  before execution**, always audit-logged with the confirming user.

**Model drafts are suggestions.** Natural-language setup (`services/nl_setup.py`) only stores
a draft. The model output is validated against the same parsers as the manual endpoints, a
person confirms, and physical actions additionally need the owner role. Semantic search
(`services/semantic_search.py`) embeds sanitised text per organisation and always filters on
`org_id`. Platform admins can disable AI per organization or cap its monthly spend
(`services/ai_controls.py`); every AI entry point checks this before calling a provider.

**The harness gates custom detectors.** `visionpilot_core.evaluation` holds the judge interface,
metrics and the identity denylist, so `make eval` and the API share one implementation.
`services/evaluation.py` stores sets, runs and detectors per organisation. A detector is
published only from a passing run of its current revision plus an admin confirm, and the result
is a tenant-only preset, not a registry entry.

**Incidents group, forwards need a person.** `services/incidents.py` joins events, media,
feedback, action deliveries, device commands and forwards into one time-ordered, org scoped,
cursor paginated timeline and produces suggested summaries through a provider interface.
`services/alarm_monitoring.py` queues a forward only for an event a person verified, re-checks
that before each send, and sends through the SSRF guarded webhook sender with the same signature
scheme. `visionpilot_core.alarm_formats` is the pure Contact ID and SIA DCS encoder. The
platform sends verified alerts to a licensed third party and is not itself a monitoring center.

**No autonomous offensive capability.** The platform will not implement actions whose
purpose is to cause physical harm to a person. Beyond principle this is unsellable: no
insurer underwrites autonomous force and it creates criminal exposure for the operator.
Detection plus fast human notification is both the legal and the effective answer.

**Life safety overrides everything.** Any lock, lockdown, or barrier action must fail
*unlocked* on fire alarm, per NFPA 101 and equivalents. Egress cannot be gated on an
ML inference. This must live at the device layer, never in cloud logic.

**Biometrics are out of the default catalog.** Presets detect *activity and events*, not
identities. Open-set face recognition of the public triggers Illinois BIPA (statutory
damages per person, no injury required) and GDPR Art. 9. If identity is ever needed, it
must be explicitly enrolled, consented individuals only.

**Tenant obligations.** Recording-consent law varies by jurisdiction. `Organization`
carries retention settings and the audit log is append-only, so tenants can evidence
compliance.

---

## 9. Data model

`apps/api/app/models.py`, migrated with Alembic. Shape:

```
Organization ─┬─ User (role, platformRole)
              ├─ CameraSource ─┬─ Zone
              │                └─ Trigger ─┬─ TriggerAction
              │                            └─ Event ─┬─ EventMedia
              │                                       ├─ ActionDelivery
              │                                       └─ Feedback
              ├─ Device            (IoT targets, phase 2)
              ├─ ApiKey            (connector auth)
              └─ AuditLog          (append-only)

ModelBinding   (global, platform-admin only)
```

Camera credentials are encrypted at rest with AES-256-GCM
(`CREDENTIAL_ENCRYPTION_KEY`) and never returned by the API.

Enums are stored as VARCHAR with a CHECK constraint rather than as Postgres enum
types: adding a value to a native enum cannot run inside a transaction alongside
other DDL, which makes routine migrations awkward for a product that will keep
gaining action types and statuses.

---

## 10. Deliberately deferred

Named so they aren't mistaken for oversights. The agreed plan to close these, in phase order, is in [ROADMAP.md](ROADMAP.md), with details in [FEATURES.md](FEATURES.md), [SECURITY.md](SECURITY.md) and [HARDWARE.md](HARDWARE.md):

- Edge agent (local Stage 0/1 inference on the connector). The connector itself is in `apps/connector`
- Hardware/IoT actions over MQTT, `Device` model and `tier` exist; no handler yet
- Mobile alert app (push is an `ActionHandler`; `fcm`/`apns` drop in)
- Voice-call action (Twilio Voice alongside the SMS handler)
- Per-preset fine-tuning (blocked on data; capture is live)
- Multi-region GPU failover, ONVIF auto-discovery, live WebRTC preview

Items that are security-relevant rather than merely unbuilt, and should be closed before
real customer footage exists (the web session item is now closed):

- **Web session storage.** Closed in phase 5 (see SECURITY.md, Cookie sessions). The refresh
  token is in a `__Host-` httpOnly cookie managed by Next route handlers under
  `apps/web/src/app/api/session`, the access token is in memory only, and Socket.IO uses 30 second
  tickets from `POST /api/auth/ws-ticket`. Browser behaviour is not verified here, see
  VERIFICATION.md.
- **`_candidates/` lifecycle rule.** Ingest uploads every motion-gated frame under this
  prefix, but only frames promoted to an `Event` get an `expires_at` and are seen by the
  retention reaper. `docker compose` sets a 1-day rule locally; production buckets need the
  equivalent or the unpromoted majority accumulates indefinitely.
- **Postgres-backed test runs.** The suites use SQLite, which matches the schema shape but
  not JSONB behaviour, the CHECK constraints, or concurrent-transaction semantics.
