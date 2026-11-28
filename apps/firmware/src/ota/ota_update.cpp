#include "ota_update.h"

namespace vp {

const SignatureVerifier& ota_verifier() {
  static RefuseAllVerifier refuse;
  return refuse;
}

}  // namespace vp
