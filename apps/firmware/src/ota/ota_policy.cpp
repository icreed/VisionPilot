#include "ota_policy.h"

#include "../protocol/json.h"
#include "../protocol/sha256.h"

namespace vp {

const char* ota_decision_name(OtaDecision d) {
  switch (d) {
    case OtaDecision::Accept: return "accept";
    case OtaDecision::Halted: return "halted";
    case OtaDecision::NotIdle: return "not_idle";
    case OtaDecision::BadSignature: return "bad_signature";
    case OtaDecision::BadManifest: return "bad_manifest";
    case OtaDecision::Rollback: return "rollback";
    case OtaDecision::TooLarge: return "too_large";
  }
  return "bad_manifest";
}

bool parse_manifest(const std::string& json, OtaManifest& out) {
  Json root;
  if (!parse_json(json, root) || root.type != Json::Type::Object) return false;
  const Json* v = root.find("version_code");
  const Json* size = root.find("size");
  const Json* hash = root.find("sha256");
  if (!v || v->type != Json::Type::Int || v->i < 1 || v->i > 0xFFFFFFFFll) return false;
  if (!size || size->type != Json::Type::Int || size->i < 1 || size->i > 0xFFFFFFFFll) return false;
  if (!hash || hash->type != Json::Type::String || hash->s.size() != 64) return false;
  std::string raw;
  if (!from_hex(hash->s, raw)) return false;
  out.version_code = uint32_t(v->i);
  out.size = uint32_t(size->i);
  out.sha256_hex = to_hex(reinterpret_cast<const uint8_t*>(raw.data()), raw.size());  // lowercase
  return true;
}

OtaDecision evaluate_ota(const std::string& manifest_json, const std::string& signature_hex,
                         const SignatureVerifier& verifier, const OtaContext& ctx,
                         OtaManifest& out) {
  if (ctx.halted) return OtaDecision::Halted;
  if (!ctx.idle_and_safe) return OtaDecision::NotIdle;
  // Signature before parsing details: nothing in an unsigned manifest is trusted.
  if (!verifier.verify(manifest_json, signature_hex)) return OtaDecision::BadSignature;
  OtaManifest m;
  if (!parse_manifest(manifest_json, m)) return OtaDecision::BadManifest;
  if (m.version_code <= ctx.current_version_code) return OtaDecision::Rollback;
  if (ctx.max_image_size != 0 && m.size > ctx.max_image_size) return OtaDecision::TooLarge;
  out = m;
  return OtaDecision::Accept;
}

bool image_matches_manifest(const OtaManifest& manifest, const std::string& sha256_of_image_hex) {
  return constant_time_equals(manifest.sha256_hex, sha256_of_image_hex);
}

}  // namespace vp
