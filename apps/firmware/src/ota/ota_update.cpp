#include "ota_update.h"

namespace vp {

#ifndef VP_OTA_KID
#define VP_OTA_KID "ota1"
#endif

const SignatureVerifier& ota_verifier() {
#ifdef VP_OTA_PUBKEY
  static Ed25519OtaVerifier verifier({{VP_OTA_KID, VP_OTA_PUBKEY}});
  return verifier;
#else
  static RefuseAllVerifier refuse;
  return refuse;
#endif
}

}  // namespace vp
