#include "keyring.h"

#include "json.h"
#include "sha256.h"

namespace vp {

KeyRing KeyRing::legacy(const std::string& key_hex) {
  KeyRing ring;
  ring.hmac.push_back({"", key_hex});
  return ring;
}

bool valid_kid(const std::string& kid) {
  if (kid.empty() || kid.size() > 32) return false;
  for (char c : kid) {
    bool ok = (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') ||
              c == '_' || c == '.' || c == '-';
    if (!ok) return false;
  }
  return true;
}

namespace {
bool is_hex_len(const std::string& s, size_t n) {
  std::string raw;
  return s.size() == n && from_hex(s, raw);
}
std::string lower(const std::string& hex) {
  std::string raw;
  if (!from_hex(hex, raw)) return hex;
  return to_hex(reinterpret_cast<const uint8_t*>(raw.data()), raw.size());
}
}  // namespace

bool KeyRing::add_hmac(const std::string& kid, const std::string& key_hex) {
  if (!valid_kid(kid) || !is_hex_len(key_hex, 64)) return false;
  for (const HmacSlot& slot : hmac)
    if (slot.kid == kid) return constant_time_equals(lower(slot.key_hex), lower(key_hex));
  hmac.push_back({kid, lower(key_hex)});
  while (hmac.size() > kMaxKeySlots) hmac.erase(hmac.begin());
  return true;
}

bool KeyRing::add_ed25519(const std::string& kid, const std::string& public_hex) {
  if (!valid_kid(kid) || !is_hex_len(public_hex, 64)) return false;
  for (const Ed25519Slot& slot : ed25519) {
    if (slot.kid != kid) continue;
    bool same = constant_time_equals(lower(slot.public_hex), lower(public_hex));
    if (same) require_ed25519 = true;
    return same;
  }
  ed25519.push_back({kid, lower(public_hex)});
  while (ed25519.size() > kMaxKeySlots) ed25519.erase(ed25519.begin());
  require_ed25519 = true;
  return true;
}

void KeyRing::note_verified(const std::string& alg, const std::string& kid) {
  if (alg == "hmac-sha256" && !hmac.empty() && hmac.back().kid == kid) {
    hmac.erase(hmac.begin(), hmac.end() - 1);
  } else if (alg == "ed25519" && !ed25519.empty() && ed25519.back().kid == kid) {
    ed25519.erase(ed25519.begin(), ed25519.end() - 1);
  }
}

std::string keyring_to_json(const KeyRing& ring) {
  Json root = Json::object();
  Json h = Json::array();
  for (const HmacSlot& slot : ring.hmac) {
    Json j = Json::object();
    j.set("kid", Json::string(slot.kid));
    j.set("key", Json::string(slot.key_hex));
    h.a.push_back(j);
  }
  Json e = Json::array();
  for (const Ed25519Slot& slot : ring.ed25519) {
    Json j = Json::object();
    j.set("kid", Json::string(slot.kid));
    j.set("pub", Json::string(slot.public_hex));
    e.a.push_back(j);
  }
  root.set("hmac", h);
  root.set("ed25519", e);
  root.set("require", Json::boolean(ring.require_ed25519));
  return canonical_json(root);
}

bool keyring_from_json(const std::string& json, KeyRing& out) {
  Json root;
  if (!parse_json(json, root) || root.type != Json::Type::Object) return false;
  const Json* h = root.find("hmac");
  const Json* e = root.find("ed25519");
  const Json* req = root.find("require");
  if (!h || h->type != Json::Type::Array || !e || e->type != Json::Type::Array || !req ||
      req->type != Json::Type::Bool)
    return false;
  KeyRing ring;
  for (const Json& item : h->a) {
    const Json* kid = item.find("kid");
    const Json* key = item.find("key");
    if (!kid || kid->type != Json::Type::String || !key || key->type != Json::Type::String ||
        !is_hex_len(key->s, 64) || (!kid->s.empty() && !valid_kid(kid->s)))
      return false;
    ring.hmac.push_back({kid->s, lower(key->s)});
  }
  for (const Json& item : e->a) {
    const Json* kid = item.find("kid");
    const Json* pub = item.find("pub");
    if (!kid || kid->type != Json::Type::String || !valid_kid(kid->s) || !pub ||
        pub->type != Json::Type::String || !is_hex_len(pub->s, 64))
      return false;
    ring.ed25519.push_back({kid->s, lower(pub->s)});
  }
  if (ring.hmac.empty() || ring.hmac.size() > kMaxKeySlots || ring.ed25519.size() > kMaxKeySlots)
    return false;
  ring.require_ed25519 = req->b;
  out = ring;
  return true;
}

bool unseal_key(const std::string& sealing_key_hex, const std::string& nonce,
                const std::string& kid, const std::string& sealed_hex, std::string& out_hex) {
  std::string key, sealed, stream;
  if (sealing_key_hex.empty()) return false;  // the device does not hold that key
  if (!from_hex(sealing_key_hex, key) || sealed_hex.size() != 64 || !from_hex(sealed_hex, sealed))
    return false;
  if (!from_hex(hmac_sha256_hex(key, "vp-key-seal|" + nonce + "|" + kid), stream)) return false;
  std::string plain(32, '\0');
  for (size_t i = 0; i < 32; i++) plain[i] = char(sealed[i] ^ stream[i]);
  out_hex = to_hex(reinterpret_cast<const uint8_t*>(plain.data()), 32);
  return true;
}

}  // namespace vp
