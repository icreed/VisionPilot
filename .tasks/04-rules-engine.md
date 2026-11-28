# 04 Rules engine

Phase 4. Needs sensor inputs from phases 1 and 3. Sources: ROADMAP.md phase 4, FEATURES.md (Rules engine, Cross-camera and sensor fusion).

- [ ] **P4-01** Conditions. Source: FEATURES.md, Rules engine.
  - Accept: boolean expressions over detections, zones, time, arming mode, sensor state and recent events. Parser validates and bounds expression size and depth, no code execution.
- [ ] **P4-02** Schedules. Source: FEATURES.md, Rules engine.
  - Accept: weekly time windows per rule, time zone aware, tested across DST changes.
- [ ] **P4-03** Arming modes. Source: FEATURES.md, Rules engine.
  - Accept: home, away, night. Each rule declares active modes. Changes from app, schedule or device input, all audited.
- [ ] **P4-04** Sensor inputs. Source: FEATURES.md, Sensor fusion.
  - Accept: door contacts, motion sensors and smoke detectors report through the device gateway into `sensor_input` state with keyset paginated history.
- [ ] **P4-05** Cross-camera and sensor fusion. Source: FEATURES.md, Sensor fusion.
  - Accept: rules combine inputs, for example door opened while away AND person on the hallway camera within 30 seconds. Corroboration raises confidence and lowers false alerts.
  - Accept: workers skip orgs with `feature.rules_engine` off.
