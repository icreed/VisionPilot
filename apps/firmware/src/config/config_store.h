// Arduino only. NVS-backed storage for DeviceConfig and the OTA anti-rollback counter.
#pragma once

#include "config.h"

namespace vp {

bool load_config(DeviceConfig& cfg);
bool save_config(const DeviceConfig& cfg);
// Wipes Wi-Fi, broker credential, signing key and org binding. Keeps the setup code.
void wipe_config();
// Per-unit setup code. Generated on first boot and printed on the serial console so the
// factory can label the unit.
std::string setup_code();
uint32_t stored_version_code();
void store_version_code(uint32_t value);

}  // namespace vp
