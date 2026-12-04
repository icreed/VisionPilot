#include "ota_policy.h"

#include "../protocol/ed25519.h"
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
    case OtaDecision::BelowMinVersion: return "below_min_version";
    case OtaDecision::NotInRollout: return "not_in_rollout";
    case OtaDecision::Blocked: return "blocked";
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
  const Json* min_v = root.find("min_version_code");
  const Json* counter = root.find("rollback_counter");
  const Json* pct = root.find("rollout_pct");
  const Json* kid = root.find("kid");
  if (min_v && (min_v->type != Json::Type::Int || min_v->i < 0 || min_v->i > 0xFFFFFFFFll)) return false;
  if (counter && (counter->type != Json::Type::Int || counter->i < 0 || counter->i > 0xFFFFFFFFll))
    return false;
  if (pct && (pct->type != Json::Type::Int || pct->i < 0 || pct->i > 100)) return false;
  if (kid && (kid->type != Json::Type::String || !valid_kid(kid->s))) return false;
  out.min_version_code = min_v ? uint32_t(min_v->i) : 0;
  out.rollback_counter = counter ? uint32_t(counter->i) : 0;
  out.rollout_pct = pct ? uint32_t(pct->i) : 100;
  out.kid = kid ? kid->s : "";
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
  if (m.rollback_counter < ctx.rollback_counter) return OtaDecision::Rollback;
  if (ctx.blocked_version_code != 0 && m.version_code == ctx.blocked_version_code)
    return OtaDecision::Blocked;
  if (m.min_version_code > ctx.current_version_code) return OtaDecision::BelowMinVersion;
  if (m.rollout_pct < 100 && rollout_bucket(ctx.device_id, m.version_code) >= m.rollout_pct)
    return OtaDecision::NotInRollout;
  if (ctx.max_image_size != 0 && m.size > ctx.max_image_size) return OtaDecision::TooLarge;
  out = m;
  return OtaDecision::Accept;
}

uint32_t rollout_bucket(const std::string& device_id, uint32_t version_code) {
  std::string digest;
  if (!from_hex(sha256_hex(device_id + "|" + std::to_string(version_code)), digest)) return 0;
  uint32_t v = (uint32_t(uint8_t(digest[0])) << 24) | (uint32_t(uint8_t(digest[1])) << 16) |
               (uint32_t(uint8_t(digest[2])) << 8) | uint32_t(uint8_t(digest[3]));
  return v % 100;
}

bool Ed25519OtaVerifier::verify(const std::string& manifest, const std::string& signature_hex) const {
  Json root;
  if (!parse_json(manifest, root) || root.type != Json::Type::Object) return false;
  const Json* kid = root.find("kid");
  if (kid && kid->type != Json::Type::String) return false;
  for (const Ed25519Slot& key : keys_) {
    bool selected = kid ? key.kid == kid->s : keys_.size() == 1;
    if (selected) return ed25519_verify_hex(manifest, signature_hex, key.public_hex);
  }
  return false;
}

bool image_matches_manifest(const OtaManifest& manifest, const std::string& sha256_of_image_hex) {
  return constant_time_equals(manifest.sha256_hex, sha256_of_image_hex);
}

}  // namespace vp
