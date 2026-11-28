#include "messages.h"

#include "json.h"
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
                                  "expires_at", "action", "params", "signature"};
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
  if (command->s.size() < 8 || command->s.size() > 64) return false;
  if (nonce->s.size() < 8 || nonce->s.size() > 64) return false;
  cmd.device_id = device->s;
  cmd.command_id = command->s;
  cmd.nonce = nonce->s;
  cmd.issued_at = issued->i;
  cmd.expires_at = expires->i;
  return true;
}

bool params_ok(const Json& params, Command& cmd) {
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

}  // namespace

Rejection verify_command(const std::string& raw, const std::string& key_hex,
                         const std::string& device_id, int64_t now, NonceWindow& nonces,
                         Command& out) {
  Json root;
  if (!parse_json(raw, root)) return Rejection::Malformed;
  Command cmd;
  if (!shape_ok(root, cmd)) return Rejection::Malformed;

  const Json* sig = root.find("signature");
  Json body = root;
  body.erase("signature");
  std::string expected = sign(key_hex, body);
  if (!sig || sig->s.empty() || expected.empty() || !constant_time_equals(sig->s, expected))
    return Rejection::BadSignature;
  if (cmd.device_id != device_id) return Rejection::WrongDevice;
  if (cmd.expires_at <= now) return Rejection::Expired;
  if (cmd.issued_at > now + kMaxClockSkewSeconds) return Rejection::NotYetValid;
  if (root.find("action")->s != kAction) return Rejection::UnknownAction;
  if (!params_ok(*root.find("params"), cmd)) return Rejection::BadParams;
  if (nonces.seen(cmd.nonce)) return Rejection::Replay;
  nonces.remember(cmd.nonce);
  out = cmd;
  return Rejection::None;
}

std::string build_ack(const std::string& key_hex, const std::string& device_id,
                      const std::string& command_id, bool accepted, bool has_state, bool state,
                      const std::string& reason, int64_t ts) {
  Json m = Json::object();
  m.set("device_id", Json::string(device_id));
  m.set("command_id", Json::string(command_id));
  m.set("status", Json::string(accepted ? "accepted" : "rejected"));
  m.set("state", has_state ? Json::boolean(state) : Json::null());
  m.set("reason", reason.empty() ? Json::null() : Json::string(reason.substr(0, 200)));
  m.set("ts", Json::integer(ts));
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
  m.set("signature", Json::string(sign(key_hex, m)));
  return canonical_json(m);
}

}  // namespace vp
