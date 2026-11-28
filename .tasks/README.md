# Tasks

Spec and task breakdown for the device platform roadmap. The source documents are in [`docs/`](../docs): ROADMAP, FEATURES, SECURITY, SCALABILITY, ADMIN_AND_FLAGS, HARDWARE, COMPLIANCE.

## Files

| File | Content |
|---|---|
| [SPEC.md](SPEC.md) | Requirements, non-functional requirements, safety constraints, data model additions, API and protocol summary |
| [00-cross-cutting.md](00-cross-cutting.md) | Security hardening, keyset pagination, feature flags, admin console, PWA shell. Applies to every phase |
| [01-device-platform.md](01-device-platform.md) | Phase 1 |
| [02-actions-webhook-push-voice.md](02-actions-webhook-push-voice.md) | Phase 2 |
| [03-connector.md](03-connector.md) | Phase 3 |
| [04-rules-engine.md](04-rules-engine.md) | Phase 4 |
| [05-production-basics.md](05-production-basics.md) | Phase 5 |
| [06-differentiators.md](06-differentiators.md) | Phase 6 |

## Build order

1. Cross-cutting foundations (flags, pagination, security baseline), built together with phase 1
2. Phase 1 device platform
3. Phase 2 webhook, push, voice
4. Phase 3 connector
5. Phase 4 rules engine
6. Phase 5 production basics
7. Phase 6 differentiators

## Task format

```
- [ ] **P1-03** Title. Source: docs/FILE.md, section.
  - Accept: observable acceptance criterion
  - Accept: another criterion
```

- Ids: `X-NN` for cross-cutting, `P<phase>-NN` for phases.
- Every item in `docs/FEATURES.md` maps to exactly one task id. The traceability table is in [SPEC.md](SPEC.md).
- Every task also meets the global definition of done in SPEC.md (flag, pagination, security controls, tests, audit).

## Status legend

| Mark | Meaning |
|---|---|
| `[ ]` | not started |
| `[~]` | in progress |
| `[x]` | done and verified (code merged, tests pass) |
| `[-]` | deferred on purpose (marked "later" in the docs) |

A box is ticked only when the behavior exists in the repository and its acceptance criteria are tested. Items already in the repository before this roadmap are ticked and noted "built".
