# 02 Actions: webhook, push, voice

Phase 2. Reuses the handler registry (`HANDLER_LIST`). Sources: ROADMAP.md phase 2, FEATURES.md (Actions, Notifications PWA push), SECURITY.md (SSRF, rate limits).

- [x] **P2-01** EMAIL and SMS actions. Built. Source: FEATURES.md, Actions.
  - Accept: handlers exist in `packages/core/visionpilot_core/actions`.
- [ ] **P2-02** WEBHOOK action. Source: FEATURES.md, Actions; SECURITY.md, SSRF.
  - Accept: handler in the registry, removed from planned list, targets pass the SSRF guard (X-02), per-target backoff and circuit breaker, idempotent, retryable flag set.
- [ ] **P2-03** VOICE action. Source: FEATURES.md, Actions; COMPLIANCE.md, ePrivacy and TCPA.
  - Accept: handler in the registry, stricter rate bucket and monthly cap, consent record and quiet hours respected, 10DLC and registration check before enabling in production.
- [ ] **P2-04** PUSH action and PWA Web Push. Source: FEATURES.md, Notifications (PWA push).
  - Accept: VAPID Web Push through the service worker, subscriptions stored per device, deleted on 404 or 410, `push_subscription` routes paginated and org scoped.
  - Accept: handler in the registry and uses the same flag gating. Service worker caches no authenticated data (X-21).
- [ ] **P2-05** Registry and UI wiring. Source: ROADMAP.md phase 2.
  - Accept: config forms for the new actions render from the model JSON Schema, tier enforcement and flags apply, tests cover each handler.
