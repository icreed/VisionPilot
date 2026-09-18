# VisionPilot — Architecture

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
| Monorepo | Turborepo + pnpm | Consistent with existing MyIDx tooling |
| Control plane | NestJS | Same as MyIDx; strong DI for the two registries |
| Web | Next.js 15 App Router, one app, RBAC route groups | One deploy for user + admin in MVP |
| Inference | Python workers (Ultralytics + hosted VLMs) | ML ecosystem is Python |
| Database | PostgreSQL via Prisma | Same as MyIDx |
| Queue / bus | Redis Streams (consumer groups) | One dependency serves TS + Python |
| Media storage | S3-compatible — **Cloudflare R2** in prod | Zero egress fees; video egress would dominate an S3 bill |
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
the Stage 1/2 gates — budget it per-tenant and alarm on it.

Never let Stage 3 be reachable without a Stage 1 gate. That is the single change that
turns this from unsellable to profitable.

### On pre-training / fine-tuning

Ship on general models with per-preset engineered prompts. Fine-tuning at launch is
not possible — there is no data yet. Every event and every piece of user feedback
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
| `EDGE_AGENT` | Connector + local Stage 0/1 — uploads only candidates | Phase 2; large sites, bandwidth savings |

Only `RTSP_DIRECT` is wired in this build (`docker-compose` ships a synthetic RTSP
camera so the pipeline runs with zero hardware). The connector is a deployment
artifact, not a new pipeline — it terminates at the same Redis stream contract.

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
│ apps/api (NestJS)                                                 │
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
| `vp:candidates` | ingest → inference | `CandidateFrame` — sourceId, capturedAtMs, frameKey, motionScore, triggerIds |
| `vp:events` | inference → api | `InferenceResult` — **raw** detections / poses / VLM verdict, no decision |
| `vp:clips:requests` | api → ingest | `ClipRequest` — eventId, centerMs, pre/post seconds, storageKey |
| `vp:clips:ready` | ingest → api | `ClipReady` — eventId, storageKey, durationMs |
| `vp:sources:control` | api → ingest, api | `SourceControl` — UPSERT / REMOVE / RELOAD_TRIGGERS |

Plus one cached key, `vp:bundle:{sourceId}`, holding a `TriggerBundle`: the stream
URL, sampling rates, and every enabled trigger with its zones, schedule, and
**precomputed inference plan**.

Contracts are declared once in `packages/shared/src/pipeline.ts` and mirrored in each
worker's `contracts.py`. Both sides validate on read.

### Where the logic lives

The language split is a deliberate seam, not an accident of tooling:

- **TypeScript owns preset logic.** `buildInferencePlan` decides which stages run;
  `interpret` reads raw output and decides matched / confidence / summary. Both live
  in `packages/presets`, and the plan is precomputed into the cached bundle by the
  API.
- **Python owns model execution only.** A worker receives a plan, resolves each
  capability to a `ModelBinding`, runs the model, applies the plan's declarative
  gates for early exit, and returns raw boxes / keypoints / verdict.

So a new preset is one TypeScript file and *zero* Python changes. The alternative —
implementing rules in Python, where the models are — would mean two implementations
of every detection rule, drifting apart the first time a threshold is tuned.

---

## 5. Pre-roll buffer

By the time a detection fires, the interesting moment has already passed. Ingest keeps
a rolling `RING_BUFFER_SECONDS=30` window of encoded segments on disk per source. A
`ClipRequest` for timestamp *T* is muxed from *T−5s* to *T+5s*, so alert clips show the
approach, not the aftermath. This is cheap to build now and expensive to retrofit —
clip quality is the most visible part of the product.

---

## 6. The two registries

Extensibility lives in two registries. Adding capability means adding one file.

### DetectorPreset (`packages/presets`)

```ts
interface DetectorPreset<C> {
  id: string;                  // 'loitering'
  label: string;               // user-facing
  capability: Capability;      // which model class can serve it
  supportsContext: boolean;    // does "Add Context" apply?
  configSchema: ZodType<C>;    // zones, dwell, threshold, schedule
  buildInferencePlan(cfg, context): InferencePlan;
  interpret(raw, cfg): PresetVerdict;
}
```

### ActionHandler (`packages/actions`)

```ts
interface ActionHandler<C> {
  type: string;                        // 'email' | 'sms' | 'relay'
  tier: 'NOTIFY' | 'PHYSICAL' | 'HIGH_CONSEQUENCE';
  configSchema: ZodType<C>;            // recipients[], device, channel
  execute(ctx: ActionContext, cfg: C): Promise<ActionResult>;
}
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

- **Cooldown** — per-trigger `cooldownSeconds`, enforced in Redis before any action runs.
  Without it, one loiterer generates hundreds of SMS.
- **Dedup** — `idempotencyKey = hash(triggerId, actionId, eventWindow)`; retries cannot
  double-send.
- **Retry** — exponential backoff, capped attempts, terminal `FAILED` recorded per
  delivery.
- **Ack + escalation** — recipients acknowledge; unacked alerts escalate to the next
  recipient or channel after a configured interval.
- **Fan-out** — one action holds many recipients; each gets its own `ActionDelivery` row
  so partial failure is visible.

---

## 8. Safety and legal constraints

These are design constraints, not preferences. They shape the schema.

**Action tiering.** `ActionHandler.tier` gates execution:

- `NOTIFY` — messages. Fires automatically.
- `PHYSICAL` — relays, sirens, gates. Fires automatically, **fail-safe defaults**: loss
  of connectivity or power returns to the safe state.
- `HIGH_CONSEQUENCE` — anything hard to reverse. **Requires human confirmation in-app
  before execution**, always audit-logged with the confirming user.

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

`packages/db/prisma/schema.prisma`. Shape:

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

---

## 10. Deliberately deferred

Named so they aren't mistaken for oversights:

- Connector + edge agent packaging (abstraction is in place)
- Hardware/IoT actions over MQTT — `Device` model and `tier` exist; no handler yet
- Mobile alert app (push is an `ActionHandler`; `fcm`/`apns` drop in)
- Voice-call action (Twilio Voice alongside the SMS handler)
- Per-preset fine-tuning (blocked on data; capture is live)
- Multi-region GPU failover, ONVIF auto-discovery, live WebRTC preview

Two that are security-relevant rather than merely unbuilt, and should be closed before
real customer footage exists:

- **Web session storage.** `apps/web` keeps tokens in `sessionStorage`, so an XSS bug
  escalates to a session compromise. The fix is a Next route-handler proxy holding the
  refresh token in an httpOnly cookie, plus short-lived tickets for the WebSocket
  handshake. Contained to `apps/web/src/lib/api.ts` and a few route handlers.
- **`_candidates/` lifecycle rule.** Ingest uploads every motion-gated frame under this
  prefix, but only frames promoted to an `Event` get an `expiresAt` and are seen by the
  retention reaper. Without a ~1 day object-lifecycle rule on the prefix, the unpromoted
  majority accumulates indefinitely — a cost problem and a retention-compliance one.
