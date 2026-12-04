#include "messages.h"

#include "json.h"
#include "ed25519.h"
#include "sha256.h"

namespace vp {

const char* rejection_name(Rejection r) {
  switch (r) {
    case Rejection::None: return "ok";
    case Rejection::Malformed: return "malformed";
    case Rejection::BadSignature: return "bad_signature";
    case Rejection::Expired: return "expired";
    case Rejection::NotYetValid: return "not_yet_valid";
    case Rejection::Replay: return "replay";
    case Rejection::WrongDevice: return "wrong_device";
    case Rejection::UnknownAction: return "unknown_action";
    case Rejection::BadParams: return "bad_params";
    case Rejection::UnknownKey: return "unknown_key";
    case Rejection::Downgrade: return "downgrade";
  }
  return "malformed";
}

void NonceWindow::remember(const std::string& nonce) {
  if (set_.insert(nonce).second) order_.push_back(nonce);
  while (order_.size() > size_) {
    set_.erase(order_.front());
    order_.pop_front();
  }
}

namespace {

const std::string kAction = "relay.set";
const std::string kRotate = "key.rotate";
const std::string kAlgHmac = "hmac-sha256";
const std::string kAlgEd25519 = "ed25519";

bool is_string(const Json* j) { return j && j->type == Json::Type::String; }
bool is_int(const Json* j) { return j && j->type == Json::Type::Int; }

std::string sign(const std::string& key_hex, const Json& unsigned_body) {
  std::string key;
  if (!from_hex(key_hex, key)) return "";
  return hmac_sha256_hex(key, canonical_json(unsigned_body));
}

// Shape check equal to the server's pydantic model: exact key set, types, length bounds.
bool shape_ok(const Json& root, Command& cmd) {
  if (root.type != Json::Type::Object) return false;
  static const char* allowed[] = {"device_id", "command_id", "nonce", "issued_at",
                                  "expires_at", "action", "params", "signature", "alg", "kid"};
  for (const auto& kv : root.o) {
    bool ok = false;
    for (const char* name : allowed) ok = ok || kv.first == name;
    if (!ok) return false;
  }
  const Json* device = root.find("device_id");
  const Json* command = root.find("command_id");
  const Json* nonce = root.find("nonce");
  const Json* issued = root.find("issued_at");
  const Json* expires = root.find("expires_at");
  const Json* action = root.find("action");
  const Json* params = root.find("params");
  const Json* signature = root.find("signature");
  if (!is_string(device) || !is_string(command) || !is_string(nonce) || !is_int(issued) ||
      !is_int(expires) || !is_string(action) || !params || params->type != Json::Type::Object)
    return false;
  if (signature && !is_string(signature)) return false;
  const Json* alg = root.find("alg");
  const Json* kid = root.find("kid");
  // A present but null alg or kid would change the signed bytes versus the server: refuse it.
  if (alg && (!is_string(alg) || alg->s.size() > 20)) return false;
  if (kid && (!is_string(kid) || kid->s.size() > 32)) return false;
  if (command->s.size() < 8 || command->s.size() > 64) return false;
  if (nonce->s.size() < 8 || nonce->s.size() > 64) return false;
  cmd.device_id = device->s;
  cmd.command_id = command->s;
  cmd.nonce = nonce->s;
  cmd.issued_at = issued->i;
  cmd.expires_at = expires->i;
  return true;
}

// Hex of the HMAC key named `skid` (empty when this device does not hold it).
std::string ring_sealing_key(const KeyRing& ring, const std::string& skid) {
  for (const HmacSlot& slot : ring.hmac)
    if (slot.kid == skid) return slot.key_hex;
  return "";
}

bool relay_params_ok(const Json& params, Command& cmd) {
  for (const auto& kv : params.o)
    if (kv.first != "state" && kv.first != "duration_s") return false;
  const Json* state = params.find("state");
  if (!state || state->type != Json::Type::Bool) return false;
  cmd.state = state->b;
  const Json* duration = params.find("duration_s");
  cmd.has_duration = false;
  if (duration && duration->type != Json::Type::Null) {
    if (!is_int(duration) || duration->i < 1 || duration->i > 86400) return false;
    cmd.has_duration = true;
    cmd.duration_s = duration->i;
  }
  return true;
}

bool lower_hex64(const std::string& s) {
  if (s.size() != 64) return false;
  for (char c : s)
    if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f'))) return false;
  return true;
}

bool rotate_params_ok(const Json& params, Command& cmd) {
  for (const auto& kv : params.o)
    if (kv.first != "alg" && kv.first != "kid" && kv.first != "key" && kv.first != "skid")
      return false;
  const Json* alg = params.find("alg");
  const Json* kid = params.find("kid");
  const Json* key = params.find("key");
  const Json* skid = params.find("skid");
  if (!is_string(alg) || (alg->s != kAlgHmac && alg->s != kAlgEd25519)) return false;
  if (!is_string(kid) || !valid_kid(kid->s)) return false;
  if (!is_string(key) || !lower_hex64(key->s)) return false;
  std::string skid_value;
  if (skid) {
    if (!is_string(skid) || skid->s.size() > 32) return false;
    if (!skid->s.empty() && !valid_kid(skid->s)) return false;
    skid_value = skid->s;
  }
  cmd.rot_alg = alg->s;
  cmd.rot_kid = kid->s;
  cmd.rot_key_hex = key->s;
  cmd.rot_skid = skid_value;
  return true;
}

bool params_ok(const std::string& action, const Json& params, Command& cmd) {
  return action == kRotate ? rotate_params_ok(params, cmd) : relay_params_ok(params, cmd);
}

// Picks the key by alg and kid, mirroring the server. Policy checks come first because they
// depend only on unauthenticated fields.
Rejection check_signature(const Json& root, const KeyRing& ring, Command& cmd) {
  const Json* alg_j = root.find("alg");
  const Json* kid_j = root.find("kid");
  bool has_alg = alg_j && alg_j->type == Json::Type::String;
  bool has_kid = kid_j && kid_j->type == Json::Type::String;
  const Json* sig = root.find("signature");
  Json body = root;
  body.erase("signature");
  std::string sig_hex = sig ? sig->s : "";

  if (!has_alg) {
    if (has_kid) return Rejection::Malformed;
    if (ring.require_ed25519) return Rejection::Downgrade;
    for (const HmacSlot& slot : ring.hmac) {
      std::string expected = sign(slot.key_hex, body);
      if (!sig_hex.empty() && !expected.empty() && constant_time_equals(sig_hex, expected)) {
        cmd.used_alg = kAlgHmac;
        cmd.used_kid = slot.kid;
        return Rejection::None;
      }
    }
    return Rejection::BadSignature;
  }
  if (!has_kid || !valid_kid(kid_j->s)) return Rejection::Malformed;
  const std::string& alg = alg_j->s;
  const std::string& kid = kid_j->s;
  if (alg == kAlgHmac) {
    if (ring.require_ed25519) return Rejection::Downgrade;
    for (const HmacSlot& slot : ring.hmac) {
      if (slot.kid != kid) continue;
      std::string expected = sign(slot.key_hex, body);
      if (!sig_hex.empty() && !expected.empty() && constant_time_equals(sig_hex, expected)) {
        cmd.used_alg = kAlgHmac;
        cmd.used_kid = kid;
        return Rejection::None;
      }
      return Rejection::BadSignature;
    }
    return Rejection::UnknownKey;
  }
  if (alg == kAlgEd25519) {
    for (const Ed25519Slot& slot : ring.ed25519) {
      if (slot.kid != kid) continue;
      if (ed25519_verify_hex(canonical_json(body), sig_hex, slot.public_hex)) {
        cmd.used_alg = kAlgEd25519;
        cmd.used_kid = kid;
        return Rejection::None;
      }
      return Rejection::BadSignature;
    }
    return Rejection::UnknownKey;
  }
  return Rejection::Malformed;
}

}  // namespace

Rejection verify_command(const std::string& raw, const KeyRing& ring,
                         const std::string& device_id, int64_t now, NonceWindow& nonces,
                         Command& out) {
  Json root;
  if (!parse_json(raw, root)) return Rejection::Malformed;
  Command cmd;
  if (!shape_ok(root, cmd)) return Rejection::Malformed;

  Rejection sig = check_signature(root, ring, cmd);
  if (sig != Rejection::None) return sig;
  if (cmd.device_id != device_id) return Rejection::WrongDevice;
  if (cmd.expires_at <= now) return Rejection::Expired;
  if (cmd.issued_at > now + kMaxClockSkewSeconds) return Rejection::NotYetValid;
  cmd.action = root.find("action")->s;
  if (cmd.action != kAction && cmd.action != kRotate) return Rejection::UnknownAction;
  if (!params_ok(cmd.action, *root.find("params"), cmd)) return Rejection::BadParams;
  if (nonces.seen(cmd.nonce)) return Rejection::Replay;
  nonces.remember(cmd.nonce);
  out = cmd;
  return Rejection::None;
}

Rejection verify_command(const std::string& raw, const std::string& key_hex,
                         const std::string& device_id, int64_t now, NonceWindow& nonces,
                         Command& out) {
  return verify_command(raw, KeyRing::legacy(key_hex), device_id, now, nonces, out);
}

Rejection process_command(const std::string& raw, KeyRing& ring, const std::string& device_id,
                          int64_t now, NonceWindow& nonces, Command& out) {
  Command cmd;
  Rejection r = verify_command(raw, ring, device_id, now, nonces, cmd);
  if (r != Rejection::None) return r;
  if (cmd.action == kRotate) {
    bool installed = false;
    if (cmd.rot_alg == kAlgEd25519) {
      installed = ring.add_ed25519(cmd.rot_kid, cmd.rot_key_hex);
    } else {
      std::string key_hex;
      installed = unseal_key(ring_sealing_key(ring, cmd.rot_skid), cmd.nonce, cmd.rot_kid,
                             cmd.rot_key_hex, key_hex) &&
                  ring.add_hmac(cmd.rot_kid, key_hex);
    }
    if (!installed) return Rejection::BadParams;
  }
  ring.note_verified(cmd.used_alg, cmd.used_kid);
  out = cmd;
  return Rejection::None;
}

std::string build_ack(const std::string& key_hex, const std::string& device_id,
                      const std::string& command_id, bool accepted, bool has_state, bool state,
                      const std::string& reason, int64_t ts, const std::string& kid) {
  Json m = Json::object();
  m.set("device_id", Json::string(device_id));
  m.set("command_id", Json::string(command_id));
  m.set("status", Json::string(accepted ? "accepted" : "rejected"));
  m.set("state", has_state ? Json::boolean(state) : Json::null());
  m.set("reason", reason.empty() ? Json::null() : Json::string(reason.substr(0, 200)));
  m.set("ts", Json::integer(ts));
  if (!kid.empty()) m.set("kid", Json::string(kid));
  m.set("signature", Json::string(sign(key_hex, m)));
  return canonical_json(m);
}

std::string build_state_report(const std::string& key_hex, const StateInfo& info) {
  Json m = Json::object();
  m.set("device_id", Json::string(info.device_id));
  m.set("relay_on", Json::boolean(info.relay_on));
  m.set("online", Json::boolean(info.online));
  m.set("power_w", Json::null());
  m.set("firmware_version",
        info.firmware_version.empty() ? Json::null() : Json::string(info.firmware_version));
  m.set("uptime_s", info.has_uptime ? Json::integer(info.uptime_s) : Json::null());
  m.set("rssi", info.has_rssi ? Json::integer(info.rssi) : Json::null());
  m.set("override", Json::boolean(info.override_active));
  if (!info.sensors.empty()) {
    Json list = Json::array();
    for (size_t n = 0; n < info.sensors.size() && n < kMaxSensors; n++) {
      Json s = Json::object();
      s.set("name", Json::string(info.sensors[n].name));
      s.set("kind", Json::string(info.sensors[n].kind));
      s.set("active", Json::boolean(info.sensors[n].active));
      list.a.push_back(s);
    }
    m.set("sensors", list);
  }
  if (info.has_safety_timers) {
    Json t = Json::object();
    t.set("on_remaining_s", Json::integer(info.safety_timers.on_remaining_s));
    t.set("override_remaining_s", Json::integer(info.safety_timers.override_remaining_s));
    t.set("link_silent_s", Json::integer(info.safety_timers.link_silent_s));
    m.set("safety_timers", t);
  }
  m.set("ts", Json::integer(info.ts));
  if (!info.kid.empty()) m.set("kid", Json::string(info.kid));
  m.set("signature", Json::string(sign(key_hex, m)));
  return canonical_json(m);
}

}  // namespace vp
