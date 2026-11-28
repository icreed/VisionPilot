// Arduino only. Temporary access point provisioning.
#pragma once

#include "../config/config.h"

namespace vp {

// Opens a password protected AP and serves a local form until credentials are accepted, the
// 10 minute window ends, or too many wrong setup codes were entered. Blocks, and returns true
// when `cfg` now holds a provisioned configuration (already saved to NVS).
bool run_ap_provisioning(DeviceConfig& cfg);

}  // namespace vp
