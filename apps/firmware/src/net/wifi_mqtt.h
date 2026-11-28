// Arduino only. Wi-Fi, SNTP and MQTT over TLS with a pinned CA.
#pragma once

#include <functional>
#include <string>

#include "../config/config.h"

namespace vp {

class Network {
 public:
  using MessageHandler = std::function<void(const std::string& payload)>;

  explicit Network(const DeviceConfig& cfg) : cfg_(cfg) {}
  void begin(MessageHandler on_command);
  // Call from loop(). Reconnects with backoff. Returns true while the broker session is up.
  bool loop();
  bool connected();
  // Seconds since epoch, 0 until SNTP has synced. Commands are refused while 0.
  int64_t epoch() const;
  int rssi() const;
  bool publish(const char* leaf, const std::string& payload, bool retain);

 private:
  bool connect_broker();
  const DeviceConfig& cfg_;
  MessageHandler handler_;
  unsigned long next_attempt_ms_ = 0;
  unsigned long backoff_ms_ = 2000;
};

}  // namespace vp
