// Signed OTA acceptance policy. Pure and host-tested.
//
// The cryptographic signature check is behind `SignatureVerifier`. The device build wires in
// Ed25519; until that library is integrated the default verifier refuses everything, so an
// unsigned image can never be installed (fail closed).
#pragma once

#include <cstdint>
#include <string>

namespace vp {

class SignatureVerifier {
 public:
  virtual ~SignatureVerifier() {}
  virtual bool verify(const std::string& manifest, const std::string& signature_hex) const = 0;
};

class RefuseAllVerifier : public SignatureVerifier {
 public:
  bool verify(const std::string&, const std::string&) const override { return false; }
};

struct OtaManifest {
  uint32_t version_code = 0;   // monotonically increasing build number
  uint32_t size = 0;
  std::string sha256_hex;      // of the image
};

// Parses `{"sha256":"..","size":N,"version_code":N}`. Returns false when malformed.
bool parse_manifest(const std::string& json, OtaManifest& out);

enum class OtaDecision { Accept, Halted, NotIdle, BadSignature, BadManifest, Rollback, TooLarge };
const char* ota_decision_name(OtaDecision d);

struct OtaContext {
  bool halted = false;               // kill.ota flag, delivered by the platform
  bool idle_and_safe = false;        // no pending command and output in its safe state
  uint32_t current_version_code = 0; // anti-rollback counter stored in NVS
  uint32_t max_image_size = 0;       // size of the OTA partition
};

OtaDecision evaluate_ota(const std::string& manifest_json, const std::string& signature_hex,
                         const SignatureVerifier& verifier, const OtaContext& ctx,
                         OtaManifest& out);

// After download: the image bytes must hash to the signed manifest value.
bool image_matches_manifest(const OtaManifest& manifest, const std::string& sha256_of_image_hex);

}  // namespace vp
