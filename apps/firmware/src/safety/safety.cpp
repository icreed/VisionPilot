#include "safety.h"

namespace vp {

const char* verdict_reason(Verdict v) {
  switch (v) {
    case Verdict::Accepted: return "";
    case Verdict::DurationRequired: return "duration_required";
    case Verdict::RateLimitMinute: return "rate_limit_minute";
    case Verdict::RateLimitHour: return "rate_limit_hour";
    case Verdict::OverrideLockout: return "override_lockout";
  }
  return "rejected";
}

Safety::Safety(const SafetyConfig& cfg, uint64_t now_ms)
    : cfg_(cfg), on_(cfg.fail_safe_state), last_link_ms_(now_ms) {
  if (on_) on_deadline_ms_ = now_ms + uint64_t(cfg_.max_on_s) * 1000;
}

void Safety::set_on(bool on, uint64_t now_ms, uint32_t duration_s) {
  on_ = on;
  on_deadline_ms_ = on ? now_ms + uint64_t(duration_s) * 1000 : 0;
}

void Safety::prune(uint64_t now_ms) {
  while (!actuations_.empty() && now_ms - actuations_.front() >= 3600ull * 1000) actuations_.pop_front();
}

bool Safety::override_active(uint64_t now_ms) const { return now_ms < override_until_ms_; }

uint32_t Safety::override_remaining_s(uint64_t now_ms) const {
  if (now_ms >= override_until_ms_) return 0;
  return uint32_t((override_until_ms_ - now_ms + 999) / 1000);
}

uint32_t Safety::link_silent_s(uint64_t now_ms) const {
  if (now_ms <= last_link_ms_) return 0;
  return uint32_t((now_ms - last_link_ms_) / 1000);
}

uint32_t Safety::on_remaining_s(uint64_t now_ms) const {
  if (!on_ || on_deadline_ms_ <= now_ms) return 0;
  return uint32_t((on_deadline_ms_ - now_ms + 999) / 1000);
}

Verdict Safety::command(bool on, int64_t duration_s, uint64_t now_ms) {
  if (override_active(now_ms)) return Verdict::OverrideLockout;
  if (!on) {
    // Turning off is the cautious direction, so it never counts against the rate limits.
    set_on(false, now_ms, 0);
    return Verdict::Accepted;
  }
  if (duration_s <= 0) return Verdict::DurationRequired;
  prune(now_ms);
  uint32_t last_minute = 0;
  for (uint64_t t : actuations_)
    if (now_ms - t < 60ull * 1000) last_minute++;
  if (last_minute >= cfg_.max_per_minute) return Verdict::RateLimitMinute;
  if (actuations_.size() >= cfg_.max_per_hour) return Verdict::RateLimitHour;
  actuations_.push_back(now_ms);
  uint64_t capped = uint64_t(duration_s) < cfg_.max_on_s ? uint64_t(duration_s) : cfg_.max_on_s;
  set_on(true, now_ms, uint32_t(capped));
  return Verdict::Accepted;
}

void Safety::manual_toggle(uint64_t now_ms) {
  set_on(!on_, now_ms, cfg_.max_on_s);
  override_until_ms_ = now_ms + uint64_t(cfg_.override_lockout_s) * 1000;
}

void Safety::link_alive(uint64_t now_ms) {
  last_link_ms_ = now_ms;
  link_lost_handled_ = false;
}

TickEvent Safety::tick(uint64_t now_ms) {
  if (!link_lost_handled_ && now_ms - last_link_ms_ >= uint64_t(cfg_.link_timeout_s) * 1000) {
    link_lost_handled_ = true;
    if (on_ != cfg_.fail_safe_state) {
      set_on(cfg_.fail_safe_state, now_ms, cfg_.max_on_s);
      return TickEvent::LinkLostFailSafe;
    }
    return TickEvent::None;
  }
  if (on_ && on_deadline_ms_ != 0 && now_ms >= on_deadline_ms_) {
    // Max on-time always wins, including when the fail-safe state is "on" (the cap applies
    // to the fail-safe output as well, so a stuck-on output is still bounded).
    set_on(false, now_ms, 0);
    return TickEvent::MaxOnExpired;
  }
  return TickEvent::None;
}

}  // namespace vp
