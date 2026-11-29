// Arduino glue for OTA. The decisions live in ota_policy.h (manifest and acceptance) and
// ota_state.h (dual partition state machine), both host tested.
//
// Not exercised on hardware: the download loop, the esp_ota_* partition calls, secure boot v2
// and flash encryption are hardware-only (docs/VERIFICATION.md). What is wired here is the
// verifier: with an OTA public key configured (`-DVP_OTA_PUBKEY=\"<64 hex>\"`, key id
// `VP_OTA_KID`, default "ota1") images are accepted when their manifest signature verifies.
// With no key configured every image is refused.
#pragma once

#include "ota_policy.h"
#include "ota_state.h"

namespace vp {

const SignatureVerifier& ota_verifier();

}  // namespace vp
