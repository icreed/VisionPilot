// NimBLE glue for the provisioning and report service. Not compiled by the host tests and not
// yet compiled for the ESP32 either: no toolchain or hardware was available when written.
#pragma once

#include <functional>
#include <string>

namespace vp {

// `on_payload` receives the complete provisioning JSON once a session reached status "ok".
// `report` is called on every read of the report characteristic.
void ble_start(const std::string& device_name, const std::string& setup_code,
               std::function<void(const std::string&)> on_payload,
               std::function<std::string()> report);
void ble_stop();

}  // namespace vp
