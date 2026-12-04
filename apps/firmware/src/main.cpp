// VisionPilot relay firmware entry point. Arduino glue only: every rule lives in the pure
// modules (protocol/, safety/, relay/, provisioning/, ota/) that the host tests cover.
#include <Arduino.h>

#include "config/config.h"
#include "config/config_store.h"
#include "net/wifi_mqtt.h"
#include "protocol/messages.h"
#include "provisioning/provisioning.h"
#include "provisioning/provisioning_ap.h"
#include "relay/relay_gpio.h"
#include "safety/safety.h"

using namespace vp;

static DeviceConfig cfg;
static GpioRelay relay(pins::kRelay, pins::kRelayActiveHigh);
static Safety* safety = nullptr;
static Network* net = nullptr;
static NonceWindow nonces;
static KeyRing ring;  // verification keys, see protocol/keyring.h
static ResetButton reset_button;
static bool button_prev = false;
static unsigned long last_heartbeat_ms = 0;
static std::string last_command_id;
static size_t last_ring_size = 0;
static std::string last_ack;  // idempotency: a repeated command_id gets the earlier ack

// Reports and acks are signed with the newest HMAC key, so the platform sees a rotation take
// effect on the next heartbeat and retires the old key.
static const HmacSlot& signer() {
  static HmacSlot fallback;
  const HmacSlot* slot = ring.signing_hmac();
  if (!slot) {
    fallback = {"", cfg.signing_key_hex};
    return fallback;
  }
  return *slot;
}

static void save_ring() {
  cfg.keyring_json = keyring_to_json(ring);
  last_ring_size = ring.hmac.size() + ring.ed25519.size();
  save_config(cfg);
}

static StateInfo make_state(bool online) {
  StateInfo info;
  info.kid = signer().kid;
  info.device_id = cfg.device_id;
  info.relay_on = relay.get();
  info.online = online;
  info.firmware_version = FIRMWARE_VERSION;
  info.has_uptime = true;
  info.uptime_s = int64_t(millis() / 1000);
  int rssi = net ? net->rssi() : 0;
  info.has_rssi = rssi < 0;
  info.rssi = rssi;
  info.override_active = safety->override_active(millis());
  info.has_safety_timers = true;
  info.safety_timers.on_remaining_s = safety->on_remaining_s(millis());
  info.safety_timers.override_remaining_s = safety->override_remaining_s(millis());
  info.safety_timers.link_silent_s = safety->link_silent_s(millis());
  info.ts = net ? net->epoch() : 0;
  return info;
}

static void publish_state(bool heartbeat) {
  std::string body = build_state_report(signer().key_hex, make_state(true));
  net->publish("state", body, true);  // retained
  if (heartbeat) net->publish("hb", body, false);
}

static void apply_output() { relay.set(safety->relay_on()); }

static void on_command(const std::string& raw) {
  int64_t now_epoch = net->epoch();
  if (now_epoch == 0) return;  // no trusted clock, no commands
  Command cmd;
  Rejection r = process_command(raw, ring, cfg.device_id, now_epoch, nonces, cmd);
  if (r == Rejection::Replay) {
    // A re-send keeps its command_id but carries a fresh nonce, so a replay here means an
    // exact copy. Drop it silently.
    return;
  }
  if (r != Rejection::None) {
    // Unsigned or malformed input gets no reply: it would only help an attacker probe.
    if (r != Rejection::BadSignature && r != Rejection::Malformed && r != Rejection::UnknownKey &&
        r != Rejection::Downgrade)
      net->publish("ack", build_ack(signer().key_hex, cfg.device_id, "unknown", false, false,
                                    false, rejection_name(r), now_epoch, signer().kid), false);
    return;
  }
  safety->link_alive(millis());
  if (cmd.action == "key.rotate") {
    // process_command already installed the key and retired superseded ones. Persist, then ack
    // with the newest key (idempotent: a re-sent rotate installs nothing new).
    save_ring();
    net->publish("ack", build_ack(signer().key_hex, cfg.device_id, cmd.command_id, true, false,
                                  false, "", now_epoch, signer().kid), false);
    publish_state(false);
    return;
  }
  if (ring.hmac.size() + ring.ed25519.size() != last_ring_size) save_ring();
  if (cmd.command_id == last_command_id && !last_ack.empty()) {
    net->publish("ack", last_ack, false);  // same command, same ack, no second actuation
    return;
  }
  Verdict v = safety->command(cmd.state, cmd.has_duration ? cmd.duration_s : 0, millis());
  apply_output();
  last_command_id = cmd.command_id;
  last_ack = build_ack(signer().key_hex, cfg.device_id, cmd.command_id, v == Verdict::Accepted,
                       true, safety->relay_on(), verdict_reason(v), now_epoch, signer().kid);
  net->publish("ack", last_ack, false);
  publish_state(false);
}

static void factory_reset() {
  wipe_config();
  relay.set(cfg.fail_safe_state);  // safe state first
  delay(200);
  ESP.restart();  // boots into provisioning
}

void setup() {
  Serial.begin(115200);
  load_config(cfg);
  if (cfg.keyring_json.empty() || !keyring_from_json(cfg.keyring_json, ring))
    ring = KeyRing::legacy(cfg.signing_key_hex);
  last_ring_size = ring.hmac.size() + ring.ed25519.size();
  // Output is driven to the safe state before anything else, including after a watchdog reset.
  relay.begin(cfg.fail_safe_state);
  pinMode(pins::kButton, INPUT_PULLUP);
  Serial.printf("VisionPilot relay %s, setup code %s\n", FIRMWARE_VERSION, setup_code().c_str());

  while (!cfg.provisioned()) {
    run_ap_provisioning(cfg);
    if (!cfg.provisioned()) load_config(cfg);
  }

  SafetyConfig sc;
  sc.max_on_s = cfg.max_on_s;
  sc.fail_safe_state = cfg.fail_safe_state;
  safety = new Safety(sc, millis());
  apply_output();
  net = new Network(cfg);
  net->begin(on_command);
}

void loop() {
  unsigned long now = millis();
  bool pressed = digitalRead(pins::kButton) == LOW;
  if (reset_button.update(pressed, now)) factory_reset();
  if (pressed && !button_prev) {  // short press edge: manual override
    safety->manual_toggle(now);
    apply_output();
    if (net->connected()) publish_state(false);
  }
  button_prev = pressed;

  bool up = net->loop();
  if (up) safety->link_alive(now);
  if (safety->tick(now) != TickEvent::None) {
    apply_output();
    if (up) publish_state(false);
  }
  if (up && now - last_heartbeat_ms >= kHeartbeatSeconds * 1000UL) {
    last_heartbeat_ms = now;
    publish_state(true);
  }
  delay(10);
}
