// On-device safety rules. Enforced here regardless of what the cloud says.
//
// Pure logic: time is passed in as monotonic milliseconds, the relay is only a bool. That keeps
// it host-testable and makes every rule a unit test.
#pragma once

#include <cstdint>
#include <deque>
#include <string>

namespace vp {

struct SafetyConfig {
  uint32_t max_on_s = 300;                 // device cap on any "on" period
  bool fail_safe_state = false;            // output state on link loss or boot
  uint32_t link_timeout_s = 120;           // no valid cloud traffic for this long means link lost
  uint32_t max_per_minute = 6;             // "on" actuations from commands
  uint32_t max_per_hour = 60;
  uint32_t override_lockout_s = 600;       // cloud commands refused after a manual press
};

enum class Verdict { Accepted, DurationRequired, RateLimitMinute, RateLimitHour, OverrideLockout };
const char* verdict_reason(Verdict v);  // reason string for the ack, empty when accepted

enum class TickEvent { None, MaxOnExpired, LinkLostFailSafe };

class Safety {
 public:
  // Starts in the fail-safe state, which is also the state after any reset or power cycle.
  Safety(const SafetyConfig& cfg, uint64_t now_ms);

  // Cloud command. `duration_s` is ignored for off and required (> 0) for on.
  Verdict command(bool on, int64_t duration_s, uint64_t now_ms);
  // Physical button. Toggles the output and starts the override lockout.
  void manual_toggle(uint64_t now_ms);
  // Call whenever a valid cloud message arrives (command or broker connection alive).
  void link_alive(uint64_t now_ms);
  // Call often. Reports why the output changed on its own, if it did.
  TickEvent tick(uint64_t now_ms);

  bool relay_on() const { return on_; }
  bool override_active(uint64_t now_ms) const;
  // Seconds until the max-on timer turns the output off, 0 when off.
  uint32_t on_remaining_s(uint64_t now_ms) const;
  // Seconds left in the manual override lockout, 0 when none.
  uint32_t override_remaining_s(uint64_t now_ms) const;
  // Seconds since the last valid cloud traffic.
  uint32_t link_silent_s(uint64_t now_ms) const;

 private:
  void set_on(bool on, uint64_t now_ms, uint32_t duration_s);
  void prune(uint64_t now_ms);

  SafetyConfig cfg_;
  bool on_;
  uint64_t on_deadline_ms_ = 0;
  uint64_t last_link_ms_;
  uint64_t override_until_ms_ = 0;
  bool link_lost_handled_ = false;
  std::deque<uint64_t> actuations_;
};

}  // namespace vp
