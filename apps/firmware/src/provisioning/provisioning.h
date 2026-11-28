// Provisioning window and factory reset button logic. Pure, host-tested.
#pragma once

#include <cstdint>
#include <string>

namespace vp {

const uint64_t kProvisioningWindowMs = 10ull * 60 * 1000;  // AP closes after 10 minutes
const int kMaxSetupCodeAttempts = 5;
const uint64_t kFactoryResetHoldMs = 10ull * 1000;

enum class SubmitResult { Accepted, WindowClosed, BadCode, Locked };

// One provisioning window. Wi-Fi credentials are only accepted together with the setup code
// printed on the unit, and the window closes on success, on timeout, or after too many
// wrong codes.
class ProvisioningWindow {
 public:
  ProvisioningWindow(const std::string& setup_code, uint64_t now_ms)
      : code_(setup_code), opened_ms_(now_ms) {}

  bool open(uint64_t now_ms) const {
    return !closed_ && now_ms - opened_ms_ < kProvisioningWindowMs;
  }
  SubmitResult submit(const std::string& code, uint64_t now_ms);

 private:
  std::string code_;
  uint64_t opened_ms_;
  int failures_ = 0;
  bool closed_ = false;
};

// Fires once when the button has been held for the full hold time.
class ResetButton {
 public:
  bool update(bool pressed, uint64_t now_ms);

 private:
  bool held_ = false;
  bool fired_ = false;
  uint64_t since_ms_ = 0;
};

}  // namespace vp
