// Relay output. The pure part (pin polarity) is host-tested; the GPIO part is Arduino only.
//
// Hardware contract: a dry contact rated for low voltage and low current (see
// docs/wiring.md). The firmware never drives mains. Higher loads need an external transistor
// stage or an extra relay chosen and installed by the user.
#pragma once

namespace vp {

// Level to write to the driver pin for a logical state. Many relay boards are active low.
inline bool pin_level(bool on, bool active_high) { return active_high ? on : !on; }

class RelayOutput {
 public:
  virtual ~RelayOutput() {}
  virtual void set(bool on) = 0;
  virtual bool get() const = 0;
};

// In-memory output for host tests.
class FakeRelay : public RelayOutput {
 public:
  void set(bool on) override { on_ = on; writes++; }
  bool get() const override { return on_; }
  int writes = 0;

 private:
  bool on_ = false;
};

}  // namespace vp
