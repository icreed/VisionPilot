// Signed command, ack and state messages. Mirrors packages/core visionpilot_core.devices.protocol.
//
// Verification order matches the server: signature first, so an attacker without the key
// learns nothing from the expiry or replay answers, and the nonce is remembered only after
// every other check passed, so a rejected command cannot poison the window.
#pragma once

#include <cstdint>
#include <deque>
#include <set>
#include <string>
#include <vector>

#include "keyring.h"

namespace vp {

enum class Rejection {
  None,
  Malformed,
  BadSignature,
  Expired,
  NotYetValid,
  Replay,
  WrongDevice,
  UnknownAction,
  BadParams,
  UnknownKey,  // the envelope names a key id this device does not hold
  Downgrade,   // HMAC where Ed25519 is required
};

// Wire names, identical to the server's Rejection enum values.
const char* rejection_name(Rejection r);

const int64_t kMaxClockSkewSeconds = 120;
const size_t kNonceWindowSize = 64;  // smaller than the server's 256: RAM is scarce, TTL is 30 s

class NonceWindow {
 public:
  explicit NonceWindow(size_t size = kNonceWindowSize) : size_(size) {}
  bool seen(const std::string& nonce) const { return set_.count(nonce) > 0; }
  void remember(const std::string& nonce);

 private:
  size_t size_;
  std::deque<std::string> order_;
  std::set<std::string> set_;
};

struct Command {
  std::string device_id;
  std::string command_id;
  std::string nonce;
  int64_t issued_at = 0;
  int64_t expires_at = 0;
  bool state = false;
  bool has_duration = false;
  int64_t duration_s = 0;
  // "relay.set" or "key.rotate". The caller dispatches on this after verification.
  std::string action;
  // Signature scheme and key that verified the command (kid empty for the legacy key).
  std::string used_alg;
  std::string used_kid;
  // key.rotate parameters, already shape checked.
  std::string rot_alg;
  std::string rot_kid;
  std::string rot_key_hex;
  std::string rot_skid;
};

// `key_hex` is the signing key as issued by the claim (hex of the raw bytes). Legacy form: one
// HMAC key and no key ids.
Rejection verify_command(const std::string& raw, const std::string& key_hex,
                         const std::string& device_id, int64_t now, NonceWindow& nonces,
                         Command& out);

// Full form: verify against the key ring (HMAC and Ed25519, key ids, downgrade policy). Does
// not change the ring.
Rejection verify_command(const std::string& raw, const KeyRing& ring,
                         const std::string& device_id, int64_t now, NonceWindow& nonces,
                         Command& out);

// Verify, then act on the key ring: a `key.rotate` installs the pending key (BadParams when it
// cannot be installed) and the verifying key is noted so superseded keys retire. Use this on
// the device. Relay commands leave the ring alone apart from retiring old keys.
Rejection process_command(const std::string& raw, KeyRing& ring, const std::string& device_id,
                          int64_t now, NonceWindow& nonces, Command& out);

// Returns a signed, canonical ack. `reason` empty means null.
// `kid` names the HMAC key that signs it and is left out while empty (legacy key).
std::string build_ack(const std::string& key_hex, const std::string& device_id,
                      const std::string& command_id, bool accepted, bool has_state, bool state,
                      const std::string& reason, int64_t ts, const std::string& kid = "");

// One sensor input. `kind` is CONTACT, MOTION or SMOKE; `active` means open or triggered.
struct SensorInfo {
  std::string name;  // 1..40 chars of [A-Za-z0-9 _.-], validated by the server
  std::string kind;
  bool active = false;
};

const size_t kMaxSensors = 8;  // matches StateReport.sensors max_length on the server

// Safety timers in whole seconds. Left out of the signed bytes unless `has_safety_timers`.
struct SafetyTimersInfo {
  uint32_t on_remaining_s = 0;
  uint32_t override_remaining_s = 0;
  uint32_t link_silent_s = 0;
};

struct StateInfo {
  std::string device_id;
  bool relay_on = false;
  bool online = true;
  std::string firmware_version;  // empty means null
  bool has_uptime = false;
  int64_t uptime_s = 0;
  bool has_rssi = false;
  int rssi = 0;
  bool override_active = false;
  // Left out of the signed bytes while empty, like the server, so reports without sensors are
  // unchanged. Entries beyond kMaxSensors are dropped.
  std::vector<SensorInfo> sensors;
  bool has_safety_timers = false;
  SafetyTimersInfo safety_timers;
  int64_t ts = 0;
  std::string kid;  // HMAC key id that signs the report, left out while empty
};

// Used for both the retained `state` message and the 60 second `hb` message.
// power_w is always null: the hardware has no current sensing.
std::string build_state_report(const std::string& key_hex, const StateInfo& info);

}  // namespace vp
