# VisionPilot

AI-powered surveillance monitoring. Connect the cameras you already have, define
**Triggers** (a preset detection rule plus your own freeform context), and attach
**Trigger Actions** that fire the moment something matches.

Architecture and the reasoning behind every decision: [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

---

## What works today

The first vertical slice, end to end:

| | |
|---|---|
| **Cameras** | RTSP/RTSPS sources, encrypted credentials, drawable zones |
| **Presets** | `person_in_zone`, `loitering`, `fall_detected` |
| **Add Context** | Freeform text evaluated by a vision-language model per detection |
| **Actions** | Email (Resend), SMS (Twilio) — with cooldown, retry, ack, escalation |
| **Events** | Live feed over WebSocket, snapshot + 10s clip, true/false-positive feedback |
| **Admin** | Per-preset model routing, invisible to tenants |

---

## Repository layout

```
apps/
  api          NestJS control plane + stream consumers + cron sweeps
  web          Next.js 15 dashboard (user + admin)
  ingest       Python: RTSP decode, Stage 0 motion gating, ring buffer, clips
  inference    Python: model router, cascade Stages 1-3
packages/
  db           Prisma schema, client, seed
  shared       TS contracts, geometry, crypto, schedule, dedup
  presets      Detector preset registry        <- add a detection rule here
  actions      Action handler registry         <- add a trigger action here
  contracts-py Pydantic mirrors of the wire contracts + Redis bus
docs/
  ARCHITECTURE.md
```

---

## Local setup

Requires Node 22, pnpm 10, Python 3.11, Docker.

```bash
# 1. Infrastructure: Postgres, Redis, MinIO, and a synthetic RTSP camera
pnpm infra:up

# 2. Environment
cp .env.example .env
# Generate the two secrets it needs:
#   openssl rand -hex 32   -> JWT_SECRET
#   openssl rand -hex 32   -> CREDENTIAL_ENCRYPTION_KEY

# 3. TypeScript side
pnpm install
pnpm db:generate
pnpm db:push
pnpm db:seed          # demo tenant, 3 triggers, model bindings

# 4. Python workers
python3.11 -m venv .venv
.venv/bin/pip install -e packages/contracts-py -e apps/ingest
.venv/bin/pip install -e "apps/inference[models]"   # pulls torch, ~2GB
```

Run it:

```bash
pnpm dev                                    # API :4000 + web :3000
.venv/bin/visionpilot-ingest                # separate terminal
.venv/bin/visionpilot-inference             # separate terminal
```

Sign in at <http://localhost:3000> with `owner@demo.test` / `visionpilot-dev`.
Platform admin (for the model routing page): `admin@visionpilot.test`, same password.

`docker compose` includes a synthetic RTSP camera at `rtsp://localhost:8554/test`, so the
pipeline is exercisable with no hardware. Notifications default to **dry run** — they are
logged, not sent, until `NOTIFICATIONS_DRY_RUN=false`.

---

## Tests

```bash
pnpm typecheck                                          # all TS packages
pnpm --filter @visionpilot/db exec prisma validate      # schema
.venv/bin/python -m pytest packages/contracts-py apps/inference -q
```

Two suites carry most of the weight:

- **`packages/contracts-py/tests`** — proves the Pydantic models and the Zod schemas have
  not drifted. That drift is this architecture's main structural risk, since it would show
  up in production as a worker quietly dropping messages.
- **`apps/inference/tests`** — stub providers that *count invocations*, which is how the
  cascade's cost gates are actually proven rather than assumed. Every skipped VLM call is
  money, so "Stage 1 found nothing → zero VLM calls" is asserted, not hoped for.

---

## Extending it

The two registries are the whole extensibility story.

**A new detection type** — one file in `packages/presets/src/presets/`, appended to
`PRESET_LIST`. The API exposes it, the trigger builder renders its config form from its
Zod schema, and the model router resolves its capability. No API change, no frontend
change, no Python change.

**A new trigger action** — one file in `packages/actions/src/handlers/`, appended to
`HANDLER_LIST`. The orchestrator picks it up and the builder renders its config form.
`VOICE`, `PUSH`, `WEBHOOK`, and `RELAY` are already declared as planned and surface in the
UI as unavailable.

This holds because preset logic lives only in TypeScript. The Python workers receive a
precomputed plan, run the models it names *by capability*, and return raw output — so
there is never a second implementation of a detection rule to keep in sync.

---

## Safety constraints

These are design constraints, not preferences, and they shape the schema. Full reasoning
in [ARCHITECTURE.md §8](docs/ARCHITECTURE.md).

- **Action tiers.** `NOTIFY` fires automatically. `PHYSICAL` fires automatically with
  fail-safe defaults. `HIGH_CONSEQUENCE` requires in-app human confirmation, always
  audit-logged with the confirming user.
- **No autonomous offensive capability.** The platform will not implement actions whose
  purpose is to cause physical harm. Detection plus fast human notification is both the
  legal and the effective answer.
- **Life safety overrides everything.** Any lock or barrier action must fail *unlocked* on
  fire alarm (NFPA 101 and equivalents). Egress cannot depend on an ML inference.
- **No biometrics in the default catalog.** Presets detect activity and events, not
  identities. Open-set face recognition triggers Illinois BIPA and GDPR Art. 9.

---

## Before production

Known gaps, named so they are not mistaken for oversights:

1. **Web session hardening.** Tokens currently live in `sessionStorage`, so an XSS bug
   becomes a session compromise. Replace with a Next route-handler proxy holding the
   refresh token in an httpOnly cookie plus short-lived WebSocket tickets. See the note at
   the top of `apps/web/src/lib/api.ts`.
2. **Object lifecycle rule.** Set ~1 day expiry on the `_candidates/` prefix. The
   retention reaper only knows about frames promoted to an Event; the unpromoted majority
   would otherwise accumulate forever.
3. **GPU hosting.** Railway has no GPUs — run `apps/inference` on Modal, RunPod, or Fly
   GPU. The control plane can stay on Railway.
4. **The connector.** Cloud-only ingest cannot reach cameras behind NAT. `RTSP_DIRECT`
   works for dev and WAN-reachable NVRs; the on-site relay container is the realistic
   default for real customers and is not built yet.
5. **`prisma migrate` instead of `db push`.** Fine for the current schema iteration,
   necessary before real data exists.
