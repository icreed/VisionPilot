// Signed OTA acceptance policy. Pure and host-tested.
//
// The signature check is behind `SignatureVerifier`. `Ed25519OtaVerifier` checks an Ed25519
// signature over the exact manifest text with the OTA public key named by the manifest's `kid`.
// With no OTA key configured the default verifier refuses everything (fail closed), so an
// unsigned image can never be installed.
//
// Manifest (the platform signs the canonical JSON text, the device verifies that same text):
//   {"kid":"ota1","min_version_code":3,"rollback_counter":2,"rollout_pct":25,
//    "sha256":"..","size":N,"version_code":N}
// `kid`, `min_version_code`, `rollback_counter` and `rollout_pct` are optional.
#pragma once

#include <cstdint>
#include <string>
#include <utility>
#include <vector>

#include "../protocol/keyring.h"

namespace vp {

class SignatureVerifier {
 public:
  virtual ~SignatureVerifier() {}
  virtual bool verify(const std::string& manifest, const std::string& signature_hex) const = 0;
};

// Verifies with the OTA signing keys held on the device (separate from the command keys, so a
// command key leak cannot ship firmware). The manifest must name one of them in `kid`; when
// the device holds exactly one key and the manifest has no `kid`, that key is used.
class Ed25519OtaVerifier : public SignatureVerifier {
 public:
  explicit Ed25519OtaVerifier(std::vector<Ed25519Slot> keys) : keys_(std::move(keys)) {}
  bool verify(const std::string& manifest, const std::string& signature_hex) const override;

 private:
  std::vector<Ed25519Slot> keys_;
};

class RefuseAllVerifier : public SignatureVerifier {
 public:
  bool verify(const std::string&, const std::string&) const override { return false; }
};

struct OtaManifest {
  uint32_t version_code = 0;   // monotonically increasing build number
  uint32_t size = 0;
  std::string sha256_hex;      // of the image
  uint32_t min_version_code = 0;   // the device must already run at least this build
  uint32_t rollback_counter = 0;   // security version, never lowered on the device
  uint32_t rollout_pct = 100;      // 0..100, staged rollout share
  std::string kid;                 // OTA key id, empty when absent
};

// Parses `{"sha256":"..","size":N,"version_code":N}`. Returns false when malformed.
bool parse_manifest(const std::string& json, OtaManifest& out);

enum class OtaDecision { Accept, Halted, NotIdle, BadSignature, BadManifest, Rollback, TooLarge,
                       BelowMinVersion, NotInRollout, Blocked };
const char* ota_decision_name(OtaDecision d);

struct OtaContext {
  bool halted = false;               // kill.ota flag, delivered by the platform
  bool idle_and_safe = false;        // no pending command and output in its safe state
  uint32_t current_version_code = 0; // anti-rollback counter stored in NVS
  uint32_t max_image_size = 0;       // size of the OTA partition
  uint32_t rollback_counter = 0;     // highest security version ever confirmed on this device
  uint32_t blocked_version_code = 0; // a build that already failed boot confirmation here
  std::string device_id;             // picks the rollout bucket
};

// Stable bucket 0..99 for staged rollouts, from the device id and the target build, so a
// device sits at the same place for one release and a different place for the next.
uint32_t rollout_bucket(const std::string& device_id, uint32_t version_code);

OtaDecision evaluate_ota(const std::string& manifest_json, const std::string& signature_hex,
                         const SignatureVerifier& verifier, const OtaContext& ctx,
                         OtaManifest& out);

// After download: the image bytes must hash to the signed manifest value.
bool image_matches_manifest(const OtaManifest& manifest, const std::string& sha256_of_image_hex);

}  // namespace vp
