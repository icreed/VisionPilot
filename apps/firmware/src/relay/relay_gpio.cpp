#include "relay_gpio.h"

#include <Arduino.h>

namespace vp {

void GpioRelay::begin(bool initial_on) {
  on_ = initial_on;
  // Write the level before switching to output so the pin never glitches to the wrong state.
  digitalWrite(pin_, pin_level(on_, active_high_) ? HIGH : LOW);
  pinMode(pin_, OUTPUT);
}

void GpioRelay::set(bool on) {
  on_ = on;
  digitalWrite(pin_, pin_level(on_, active_high_) ? HIGH : LOW);
}

}  // namespace vp
