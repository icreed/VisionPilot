# VisionPilot

AI-powered surveillance monitoring. Connect the cameras you already have, define **Triggers**
(a preset detection rule plus your own freeform context), and attach **Trigger Actions** that fire
the moment something matches.

Architecture and the reasoning behind every decision: [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

## Documentation index

- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md): architecture and decisions
- [`docs/ROADMAP.md`](docs/ROADMAP.md): phases 1-6 with built/planned status
- [`docs/FEATURES.md`](docs/FEATURES.md): what each feature does
- [`docs/SECURITY.md`](docs/SECURITY.md): threat model and hardening
- [`docs/SCALABILITY.md`](docs/SCALABILITY.md): 500k registered / 300k active plan
- [`docs/ADMIN_AND_FLAGS.md`](docs/ADMIN_AND_FLAGS.md): admin console and feature flags
- [`docs/HARDWARE.md`](docs/HARDWARE.md): relay, ESP32, MQTT, connector, PWA
- [`docs/COMPLIANCE.md`](docs/COMPLIANCE.md): certifications and legal checklist (not legal advice)

---

## What works today

The first vertical slice, end to end:

| | |
|---|---|
| **Cameras** | RTSP/RTSPS sources, encrypted credentials, drawable zones |
| **Presets** | `person_in_zone`, `loitering`, `fall_detected` |
| **Add Context** | Freeform text evaluated by a vision-language model per detection |
| **Actions** | Email (Resend), SMS (Twilio), with cooldown, retry, ack, escalation |
| **Events** | Live feed over Socket.IO, snapshot + 10s clip, true/false-positive feedback |
| **Admin** | Per-preset model routing, invisible to tenants |

---

## Stack

**Backend is Python end to end.** The API and the ML workers share one language and one set of
contracts, which is the whole point, see "Why one language" below.

| | |
|---|---|
| API | FastAPI, SQLAlchemy 2.0 (async), Alembic, PostgreSQL, Redis |
| Auth | JWT access tokens + opaque rotating refresh tokens, bcrypt |
| Realtime | `python-socketio` (wire-compatible with `socket.io-client`) |
| Workers | asyncio, ffmpeg, OpenCV, Ultralytics YOLO11, hosted VLMs via httpx |
| Frontend | Next.js 15, React 19, Tailwind v4 |
| Storage | S3-compatible, MinIO locally, Cloudflare R2 in production |

---

## Repository layout

```
apps/
  api          FastAPI control plane + stream consumers + scheduled sweeps
  web          Next.js dashboard (user + admin)
  ingest       RTSP decode, Stage 0 motion gating, ring buffer, clips
  inference    Model router, cascade stages 1-3
packages/
  core         contracts, presets, actions, geometry, crypto  <- shared by all three services
docs/
  ARCHITECTURE.md, ROADMAP.md, FEATURES.md, SECURITY.md, SCALABILITY.md,
  ADMIN_AND_FLAGS.md, HARDWARE.md, COMPLIANCE.md
```

---

## Local setup

Requires Python 3.11, Node 22, pnpm 10, Docker.

```bash
make infra          # Postgres, Redis, MinIO, and a synthetic RTSP camera
cp .env.example .env
# Generate the two secrets it needs:
#   python -c "import secrets; print(secrets.token_hex(32))"   -> JWT_SECRET
#   python -c "import secrets; print(secrets.token_hex(32))"   -> CREDENTIAL_ENCRYPTION_KEY

make install        # Python packages, editable
make install-web    # frontend dependencies
make db-upgrade     # apply migrations
make seed           # demo tenant, 3 triggers, model bindings

make install-models # torch + ultralytics (~2GB), only needed to run inference
```

Run it, one per terminal:

```bash
make dev-api        # :4000, HTTP, Socket.IO, consumers, sweeps
make dev-web        # :3000
make dev-ingest     # needs ffmpeg on PATH
make dev-inference  # needs the models extra
```

Sign in at <http://localhost:3000> with `owner@example.com` / `visionpilot-dev`.
Platform admin (for the model routing page): `admin@visionpilot.io`, same password.

`docker compose` includes a synthetic RTSP camera at `rtsp://localhost:8554/test`, so the pipeline
is exercisable with no hardware. Notifications default to **dry run**, logged, not sent, until
`NOTIFICATIONS_DRY_RUN=false`.

---

## Tests

```bash
make verify         # lint + Python suites + frontend typecheck and build
make test-py        # Python only
make eval           # evaluation harness on bundled fixtures, offline (precision, recall, cost per alert)
make test-pg        # Postgres-only tests: DATABASE_URL=postgresql+asyncpg://... (CI runs this)
make loadtest-check # syntax check of tools/loadtest
```

Where the weight sits:

- **`packages/core/tests`**, preset behaviour against constructed frames. These are the rules
  that decide whether someone gets woken at 3am, so they are tested rather than reviewed.
- **`apps/inference/tests`**, stub providers that **count invocations**, which is how the
  cascade's cost gates are proven rather than assumed. Every skipped Stage 3 call is money.
- **`apps/api/tests`**, routing, authorisation, and tenant isolation over the real ASGI app.
  Weighted toward what would be damaging if wrong: a tenant reading another tenant's cameras, a
  stream password in a response body, a client setting its own action tier.

---

## Extending it

The two registries are the whole extensibility story.

**A new detection type**, one module in `packages/core/visionpilot_core/presets/`, appended to
`PRESET_LIST`. The API exposes it, the trigger builder renders its config form from the model's
JSON Schema, and the model router resolves its capability. No API change, no frontend change, no
worker change.

**A new trigger action**, one module in `packages/core/visionpilot_core/actions/`, appended to
`HANDLER_LIST`. The orchestrator picks it up and the builder renders its form. `VOICE`, `PUSH`,
`WEBHOOK`, and `RELAY` are already declared as planned and show in the UI as unavailable.

### Why one language

The first cut of this system had a TypeScript API and Python workers. Detection rules had to live
in exactly one place, so plans were computed in TypeScript and shipped to Python over a wire
contract, with Pydantic models mirroring Zod schemas and a 494-line test suite whose only job was
catching drift between them. Around 1,500 lines of pure overhead.

Moving the API to FastAPI deleted all of it. `packages/core` is imported directly by the API *and*
both workers, so a rule cannot drift from itself. The plan is still precomputed and cached in
Redis, but now for the reason it should be: at 1,000 cameras and 3fps, workers should not issue
thousands of config reads per second for data that changes a few times a day.

---

## Safety constraints

Design constraints, not preferences, and they shape the schema. Full reasoning in
[ARCHITECTURE.md §8](docs/ARCHITECTURE.md).

- **Action tiers.** `NOTIFY` fires automatically. `PHYSICAL` fires automatically with fail-safe
  defaults. `HIGH_CONSEQUENCE` requires in-app human confirmation, always audit-logged with the
  confirming user.
- **No autonomous offensive capability.** The platform will not implement actions whose purpose is
  to cause physical harm. Detection plus fast human notification is both the legal and the
  effective answer.
- **Life safety overrides everything.** Any lock or barrier action must fail *unlocked* on fire
  alarm (NFPA 101 and equivalents). Egress cannot depend on an ML inference.
- **No biometrics in the default catalog.** Presets detect activity and events, not identities.
  Open-set face recognition triggers Illinois BIPA and GDPR Article 9.

---

## Before production

Known gaps, named so they are not mistaken for oversights:

1. **Verify against real Postgres.** The suites run on SQLite in CI. The schema uses
   `JSON().with_variant(JSONB, "postgresql")` so the shape is identical, but JSONB behaviour, the
   VARCHAR `CHECK` constraints, and concurrent-transaction semantics are only exercised on real
   Postgres. Run `DATABASE_URL=postgresql+asyncpg://visionpilot:visionpilot@localhost:5432/visionpilot make infra db-upgrade test-pg`
   (the CI `postgres` job does the same). The `pg` tests cover JSONB, constraints and concurrent
   transactions; the other suites still use SQLite.
2. **Web session hardening.** Built in phase 5: refresh token in a `__Host-` httpOnly cookie via
   Next route handlers, access token in memory, Socket.IO tickets. Not yet run in a browser; see
   docs/VERIFICATION.md.
3. **The connector.** Cloud-only ingest cannot reach cameras behind NAT. `RTSP_DIRECT` works for
   dev and WAN-reachable NVRs; the on-site relay container is the realistic default for real
   customers and is not built yet.
4. **GPU hosting.** Railway has no GPUs, run `apps/inference` on Modal, RunPod, or Fly GPU. The
   control plane can stay on Railway.
5. **Object lifecycle.** `docker compose` sets a 1-day expiry on the `_candidates/` prefix; make
   sure the production bucket has the equivalent. The retention reaper only knows about frames
   promoted to an Event.
