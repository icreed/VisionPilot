// Arduino only. Not wired into main yet: see docs/flashing.md, "OTA status".
//
// What is implemented: the acceptance policy in ota_policy.h (kill flag, idle and safe,
// anti-rollback counter, size, signature gate, hash match). What is not: the Ed25519
// verifier (needs a library such as libsodium or monocypher) and the download loop. Until
// those land, `ota_verifier()` returns the refuse-all verifier, so no image can be installed.
#pragma once

#include "ota_policy.h"

namespace vp {

const SignatureVerifier& ota_verifier();

}  // namespace vp
