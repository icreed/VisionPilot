# 04 Rules engine

Phase 4. Needs sensor inputs from phases 1 and 3. Sources: ROADMAP.md phase 4, FEATURES.md (Rules engine, Cross-camera and sensor fusion).

- [x] **P4-01** Conditions. Source: FEATURES.md, Rules engine. Built (backend, `feature.rules_engine`): bounded parser in `packages/core/visionpilot_core/rules.py`, no code execution, size, token and depth limits, tested with hostile input. Rules API under `/api/rules`. Web pages `/rules` (list, editor with validation errors, schedule, modes, trigger attachment, arming control) and `/sensors` (list, history, arming mode on active) built; type checked and built, not tried in a browser.
  - Accept: boolean expressions over detections, zones, time, arming mode, sensor state and recent events. Parser validates and bounds expression size and depth, no code execution.
- [x] **P4-02** Schedules. Source: FEATURES.md, Rules engine. Built (backend): weekly windows per rule and per arming schedule, in their own time zone, tested across New York and London DST changes and a Sydney weekday boundary.
  - Accept: weekly time windows per rule, time zone aware, tested across DST changes.
- [x] **P4-03** Arming modes. Source: FEATURES.md, Rules engine. Built (backend): HOME, AWAY, NIGHT, rules declare modes, changes from app, schedule and device input are audited as `arming.changed`.
  - Accept: home, away, night. Each rule declares active modes. Changes from app, schedule or device input, all audited.
- [x] **P4-04** Sensor inputs. Source: FEATURES.md, Sensor fusion. Built (backend): signed device reports carry `sensors`, stored in `sensor_inputs` with keyset paginated `sensor_history`. The firmware report builder now includes `sensors` (host tested against the platform protocol, signature included), but no firmware code reads real sensor pins yet, so it was only exercised with simulated reports.
  - Accept: door contacts, motion sensors and smoke detectors report through the device gateway into `sensor_input` state with keyset paginated history.
- [x] **P4-05** Cross-camera and sensor fusion. Source: FEATURES.md, Sensor fusion. Built (backend): `sensor_then_event` and `recent_event` windows, trigger attached rules gate events and add a confidence boost, standalone rules fire from the worker. Workers skip orgs with the flag off. Standalone rules can run the actions of a trigger (`actionTriggerId`): each firing creates an Event and goes through `ActionOrchestrator` (idempotency, tiers, confirmation, cooldowns, audit). The evaluator lease has a 10 s TTL and is released after each tick. A broken attached rule passes the event, a broken standalone rule never fires. Tested on SQLite only.
  - Accept: rules combine inputs, for example door opened while away AND person on the hallway camera within 30 seconds. Corroboration raises confidence and lowers false alerts.
  - Accept: workers skip orgs with `feature.rules_engine` off.

## Phase 4 close-out

- [ ] Not verified here: Postgres, Redis, a broker, firmware that reads sensor pins, load behaviour of the 15 second evaluator, the web UI (not built).
- [ ] Still open after round 2 (needs a browser or hardware, see docs/VERIFICATION.md): browser test of the rules and sensors pages, firmware sensor pin drivers feeding `StateInfo.sensors`, arming control from the keypad hardware.
