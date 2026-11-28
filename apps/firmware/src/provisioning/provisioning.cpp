#include "provisioning.h"

#include "../protocol/sha256.h"

namespace vp {

SubmitResult ProvisioningWindow::submit(const std::string& code, uint64_t now_ms) {
  if (!open(now_ms)) return SubmitResult::WindowClosed;
  if (failures_ >= kMaxSetupCodeAttempts) {
    closed_ = true;
    return SubmitResult::Locked;
  }
  if (!constant_time_equals(code, code_)) {
    failures_++;
    if (failures_ >= kMaxSetupCodeAttempts) closed_ = true;
    return SubmitResult::BadCode;
  }
  closed_ = true;
  return SubmitResult::Accepted;
}

bool ResetButton::update(bool pressed, uint64_t now_ms) {
  if (!pressed) {
    held_ = false;
    fired_ = false;
    return false;
  }
  if (!held_) {
    held_ = true;
    since_ms_ = now_ms;
    return false;
  }
  if (!fired_ && now_ms - since_ms_ >= kFactoryResetHoldMs) {
    fired_ = true;
    return true;
  }
  return false;
}

}  // namespace vp
