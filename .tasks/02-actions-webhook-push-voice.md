# 02 Actions: webhook, push, voice

Phase 2. Reuses the handler registry (`HANDLER_LIST`). Sources: ROADMAP.md phase 2, FEATURES.md (Actions, Notifications PWA push), SECURITY.md (SSRF, rate limits).

- [x] **P2-01** EMAIL and SMS actions. Built. Source: FEATURES.md, Actions.
  - Accept: handlers exist in `packages/core/visionpilot_core/actions`.
- [x] **P2-02** WEBHOOK action. Source: FEATURES.md, Actions; SECURITY.md, SSRF.
  - Accept: handler in the registry, removed from planned list, targets pass the SSRF guard (X-02), per-target backoff and circuit breaker, idempotent, retryable flag set.
- [x] **P2-03** VOICE action. Source: FEATURES.md, Actions; COMPLIANCE.md, ePrivacy and TCPA.
  - Accept: handler in the registry, stricter rate bucket and monthly cap, consent record and quiet hours respected, 10DLC and registration check before enabling in production.
- [x] **P2-04** PUSH action and PWA Web Push. Source: FEATURES.md, Notifications (PWA push).
  - Accept: VAPID Web Push through the service worker, subscriptions stored per device, deleted on 404 or 410, `push_subscription` routes paginated and org scoped.
  - Accept: handler in the registry and uses the same flag gating. Service worker caches no authenticated data (X-21).
- [x] **P2-05** Registry and UI wiring. Source: ROADMAP.md phase 2.
  - Accept: config forms for the new actions render from the model JSON Schema, tier enforcement and flags apply, tests cover each handler.

## Implementation notes (not verified against real services)

- Flags are the existing `feature.webhooks`, `feature.push` and `feature.voice`, default off. They gate trigger action create and edit (400), the push and voice routes (404), and execution (a delivery fails permanently when its flag is off for the org).
- WEBHOOK: `packages/core/visionpilot_core/actions/webhook.py`. https only, SSRF guard on every send through the runtime sender, HMAC `X-VisionPilot-Signature`, `Idempotency-Key` stable across retries, per-host circuit breaker (in memory, per process). Tested with a fake sender only.
- PUSH: `webpush.py` implements RFC 8291 and VAPID with `cryptography`. Checked against the RFC 8291 appendix A vector and a decrypt round trip. Not exercised against FCM, Mozilla or Apple. Subscriptions are deleted on 404 and 410. Routes under `/api/push`.
- VOICE: Twilio Calls API through httpx, not run against Twilio. Needs a consent record (`/api/voice/consents`), respects quiet hours, hourly bucket and monthly cap (atomic counters in `voice_quota_counters`, fixed UTC hour and month windows, tested under concurrency on SQLite only), and refuses outside dry run unless `VOICE_REGISTRATION_CONFIRMED=true`. Quiet hours skips are not retried.
- Known limits: the webhook signing secret is part of the action config, so organisation members who can open the rule can read it. Circuit breaker state is per process. Quiet hours do not defer a call.
