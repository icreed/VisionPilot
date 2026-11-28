// BLE GATT layout and provisioning framing. Pure and host-tested; the NimBLE glue is in
// ble_gatt.cpp. Must match apps/connector/visionpilot_connector/ble.py: the shared file
// test/ble_layout.json is checked by both `make firmware-test` and the connector tests.
#pragma once

#include <cstddef>
#include <cstdint>
#include <string>
#include <vector>

#include "../provisioning/provisioning.h"

namespace vp {

constexpr const char* kBleServiceUuid = "7f4e0001-5a1b-4c2d-9e3f-0a1b2c3d4e5f";
constexpr const char* kBleSetupCodeUuid = "7f4e0002-5a1b-4c2d-9e3f-0a1b2c3d4e5f";  // write
constexpr const char* kBleProvisionUuid = "7f4e0003-5a1b-4c2d-9e3f-0a1b2c3d4e5f";  // write
constexpr const char* kBleStatusUuid = "7f4e0004-5a1b-4c2d-9e3f-0a1b2c3d4e5f";     // read
constexpr const char* kBleReportUuid = "7f4e0005-5a1b-4c2d-9e3f-0a1b2c3d4e5f";     // read

constexpr const char* kBleStatusOk = "ok";
constexpr size_t kBleChunk = 180;           // the connector writes chunks of at most this size
constexpr size_t kBleMaxReportBytes = 4000;  // the connector rejects larger reports
constexpr size_t kBleMaxProvisionBytes = 1024;

// Sizes of the writes a client makes for a payload of `total` bytes.
std::vector<size_t> ble_chunk_sizes(size_t total);

// A report is readable over BLE only when the connector would accept it.
bool ble_report_fits(const std::string& report);

// One BLE provisioning connection. The setup code must be written first; provisioning chunks
// are ignored until it was accepted. The payload (Wi-Fi credentials) is complete when the
// buffered bytes parse as a JSON object. Status is "ok" only after that, anything else is a
// failure or "wait".
class BleProvisionSession {
 public:
  BleProvisionSession(const std::string& setup_code, uint64_t now_ms)
      : window_(setup_code, now_ms) {}

  // Returns true when the code was accepted.
  bool write_setup_code(const std::string& code, uint64_t now_ms);
  // Returns false when the chunk was refused (not authorised, too large).
  bool write_provision(const std::string& chunk);

  std::string status() const;
  bool complete() const { return complete_; }
  const std::string& payload() const { return payload_; }

 private:
  ProvisioningWindow window_;
  bool authorised_ = false;
  bool failed_ = false;
  bool complete_ = false;
  std::string payload_;
};

}  // namespace vp
