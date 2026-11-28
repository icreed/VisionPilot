// Arduino only. Not compiled on the host.
#pragma once

#include "relay.h"

namespace vp {

class GpioRelay : public RelayOutput {
 public:
  GpioRelay(int pin, bool active_high) : pin_(pin), active_high_(active_high) {}
  // Drives the pin to the given safe level before anything else runs.
  void begin(bool initial_on);
  void set(bool on) override;
  bool get() const override { return on_; }

 private:
  int pin_;
  bool active_high_;
  bool on_ = false;
};

}  // namespace vp
