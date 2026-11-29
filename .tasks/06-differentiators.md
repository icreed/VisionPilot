# 06 Differentiators

Phase 6. Builds on event data and feedback from earlier phases. Sources: ROADMAP.md phase 6, FEATURES.md.

- [x] **P6-01** Per-camera thresholds from feedback. Source: FEATURES.md, Feedback learning.
  - Accept: users mark alerts correct or false, thresholds adjust within bounds per camera.
- [x] **P6-02** Few-shot examples to the VLM. Source: FEATURES.md, Feedback learning.
  - Accept: confirmed and rejected events attach to that camera's prompt, per tenant and never shared.
- [x] **P6-03** Natural-language trigger setup. Source: FEATURES.md, Natural-language triggers.
  - Accept: text produces a draft trigger (prompt, zones, schedule, actions), nothing activates without user confirmation.
- [x] **P6-04** Semantic search. Source: FEATURES.md, Semantic search.
  - Accept: frames and descriptions embedded in pgvector, tenant filtered, cursor paginated.
- [x] **P6-05** Evaluation harness. Source: FEATURES.md, Evaluation harness.
  - Accept: labelled clips run through a trigger configuration and report precision, recall and cost per alert.
- [x] **P6-06** Alarm-monitoring integration. Source: FEATURES.md, Alarm monitoring; COMPLIANCE.md.
  - Accept: verified alerts forward to a licensed monitoring service by API or SIA/Contact ID.
  - Built (backend, `feature.alarm_monitoring` default off, `kill.alarm_forwarding`): only human-verified events, explicit confirm per forward, signed SSRF-guarded HTTPS delivery with retries and dedupe, Contact ID and SIA DCS encoders. Not a monitoring center, legal review outstanding, tested against a fake receiver only.
- [x] **P6-07** Incident timelines. Source: FEATURES.md, Alarm monitoring.
  - Accept: one view per incident joins detections, frames, notifications, acknowledgements, device commands and acks in time order.
  - Built (`feature.incidents` default off): grouping, merged cursor-paginated timeline, suggested summaries (provider interface, offline template provider), minimal web page. Cross-camera tracking is not listed in phase 6 (P4-04 and P4-05 cover cross-camera fusion).
- [x] **P6-08** Custom detectors. Source: FEATURES.md, Custom detectors.
  - Accept: positive and negative examples build a few-shot detector, validated through the evaluation harness, offered as a tenant preset. Trained classifier later.
