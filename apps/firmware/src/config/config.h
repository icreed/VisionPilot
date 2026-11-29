// Compile-time settings and the persisted device configuration.
#pragma once

#include <cstdint>
#include <string>

#ifndef FIRMWARE_VERSION
#define FIRMWARE_VERSION "0.0.0-dev"
#endif
#ifndef FIRMWARE_VERSION_CODE
#define FIRMWARE_VERSION_CODE 1
#endif

namespace vp {
namespace pins {
// Dry-contact driver output. Wire it to a relay module or a transistor stage, never to mains.
const int kRelay = 26;
// Active-low relay boards are common. Set false for those.
const bool kRelayActiveHigh = true;
// Manual override and factory reset button, to ground, internal pull-up.
const int kButton = 0;
const int kStatusLed = 2;
}  // namespace pins

// Persisted in NVS. Written by provisioning, wiped by factory reset.
struct DeviceConfig {
  std::string wifi_ssid;
  std::string wifi_password;
  std::string org_id;
  std::string device_id;
  std::string mqtt_host;
  uint16_t mqtt_port = 8883;
  std::string mqtt_username;
  std::string mqtt_password;
  std::string signing_key_hex;
  // Key ring as JSON (rotated HMAC keys, platform Ed25519 keys). Empty means only the claim key.
  std::string keyring_json;
  // Safety settings, bounded again on load.
  bool fail_safe_state = false;
  uint32_t max_on_s = 300;

  bool provisioned() const {
    return !wifi_ssid.empty() && !device_id.empty() && !mqtt_host.empty() && !signing_key_hex.empty();
  }
};

const uint32_t kHeartbeatSeconds = 60;
// Hard ceiling regardless of stored config. Matches the platform's ABSOLUTE_MAX_ON_SECONDS.
const uint32_t kAbsoluteMaxOnSeconds = 3600;

// Base URL of the platform API used for the one-time claim. Override with -DVP_API_BASE.
#ifndef VP_API_BASE
#define VP_API_BASE "https://api.example.invalid"
#endif

}  // namespace vp
