// Host unit tests for the pure firmware modules. No framework: a failed CHECK is counted and
// printed, and the process exits non-zero. Run with `make firmware-test`.
#include <cstdio>
#include <fstream>
#include <sstream>

#include "../src/ble/ble_layout.h"
#include "../src/ota/ota_policy.h"
#include "../src/ota/ota_state.h"
#include "../src/protocol/ed25519.h"
#include "../src/protocol/keyring.h"
#include "../src/protocol/sha512.h"
#include "../src/protocol/json.h"
#include "../src/protocol/messages.h"
#include "../src/protocol/sha256.h"
#include "../src/provisioning/provisioning.h"
#include "../src/relay/relay.h"
#include "../src/safety/safety.h"
#include "../src/net/topics.h"

using namespace vp;

static int failures = 0;
static int checks = 0;

#define CHECK(cond)                                                      \
  do {                                                                   \
    checks++;                                                            \
    if (!(cond)) {                                                       \
      failures++;                                                        \
      std::printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond);        \
    }                                                                    \
  } while (0)

#define CHECK_EQ(a, b)                                                                     \
  do {                                                                                     \
    checks++;                                                                              \
    if (!((a) == (b))) {                                                                   \
      failures++;                                                                          \
      std::printf("FAIL %s:%d: %s != %s\n  left:  %s\n  right: %s\n", __FILE__, __LINE__, \
                  #a, #b, std::string(a).c_str(), std::string(b).c_str());                 \
    }                                                                                      \
  } while (0)

static std::string read_file(const char* path) {
  std::ifstream in(path, std::ios::binary);
  std::stringstream ss;
  ss << in.rdbuf();
  return ss.str();
}

// ------------------------------------------------------------------ hashing

static void test_sha_hmac() {
  CHECK_EQ(sha256_hex(""), "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855");
  CHECK_EQ(sha256_hex("abc"), "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
  // Multi-block input.
  CHECK_EQ(sha256_hex("abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq"),
           "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1");
  // RFC 4231 test case 1 and 2, and a key longer than the block size (case 6).
  CHECK_EQ(hmac_sha256_hex(std::string(20, '\x0b'), "Hi There"),
           "b0344c61d8db38535ca8afceaf0bf12b881dc200c9833da726e9376c2e32cff7");
  CHECK_EQ(hmac_sha256_hex("Jefe", "what do ya want for nothing?"),
           "5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843");
  CHECK_EQ(hmac_sha256_hex(std::string(131, '\xaa'),
                           "Test Using Larger Than Block-Size Key - Hash Key First"),
           "60e431591ee0b67f0d8a26aacbf5b77f8e0bc6213728c5140546040f0ee37f54");
  std::string raw;
  CHECK(from_hex("00ff", raw) && raw.size() == 2 && uint8_t(raw[1]) == 0xff);
  CHECK(!from_hex("abc", raw));
  CHECK(!from_hex("zz", raw));
  CHECK(constant_time_equals("abc", "abc"));
  CHECK(!constant_time_equals("abc", "abd"));
  CHECK(!constant_time_equals("abc", "ab"));
}

// ------------------------------------------------------------------ json

static void test_json() {
  Json j;
  CHECK(!parse_json("", j));
  CHECK(!parse_json("{\"a\":1,\"a\":2}", j));  // duplicate keys
  CHECK(!parse_json("{\"a\":1.5}", j));        // floats are refused
  CHECK(!parse_json("{\"a\":01}", j));
  CHECK(!parse_json("{\"a\":1} x", j));
  CHECK(!parse_json("[[[[[[[[[[1]]]]]]]]]]", j));  // depth limit
  CHECK(!parse_json("\"\\ud800\"", j));            // lone surrogate
  CHECK(parse_json(" {\"a\" : [1, 2]} ", j));
}

// ------------------------------------------------------------------ vectors

static std::string raw_from_hex(const std::string& hex) {
  std::string out;
  CHECK(from_hex(hex, out));
  return out;
}

static KeyRing ring_from_json(const Json& j) {
  KeyRing ring;
  for (const Json& k : j.find("hmac")->a) ring.hmac.push_back({k.find("kid")->s, k.find("key_hex")->s});
  for (const Json& k : j.find("ed25519")->a)
    ring.ed25519.push_back({k.find("kid")->s, k.find("public_hex")->s});
  ring.require_ed25519 = j.find("require_ed25519")->b;
  return ring;
}

static std::string kids_of(const Json& list) {
  std::string out;
  for (const Json& k : list.a) out += "[" + k.s + "]";
  return out;
}

static void check_ring_state(const KeyRing& ring, const Json& after, const std::string& name) {
  std::string hmac, ed, want_hmac = kids_of(*after.find("hmac_kids")),
                         want_ed = kids_of(*after.find("ed25519_kids"));
  for (const HmacSlot& s : ring.hmac) hmac += "[" + s.kid + "]";
  for (const Ed25519Slot& s : ring.ed25519) ed += "[" + s.kid + "]";
  if (hmac != want_hmac || ed != want_ed || ring.require_ed25519 != after.find("require_ed25519")->b)
    std::printf("ring state after '%s': hmac %s ed %s require %d\n", name.c_str(), hmac.c_str(),
                ed.c_str(), int(ring.require_ed25519));
  CHECK_EQ(hmac, want_hmac);
  CHECK_EQ(ed, want_ed);
  CHECK(ring.require_ed25519 == after.find("require_ed25519")->b);
}

static void test_keyed_vectors(const Json& v, const std::string& device, int64_t now) {
  for (const Json& item : v.find("ed25519")->a) {
    std::string msg = raw_from_hex(item.find("message_hex")->s);
    bool ok = ed25519_verify_hex(msg, item.find("signature_hex")->s, item.find("public_hex")->s);
    if (ok != item.find("valid")->b)
      std::printf("ed25519 vector '%s' wrong\n", item.find("name")->s.c_str());
    CHECK(ok == item.find("valid")->b);
  }
  CHECK_EQ(sha512_hex("abc").substr(0, 32), std::string("ddaf35a193617abacc417349ae204131"));
  CHECK(!ed25519_verify_hex("x", "00", "00"));  // wrong lengths never verify

  for (const Json& item : v.find("keyed_commands")->a) {
    KeyRing ring = ring_from_json(*item.find("ring"));
    NonceWindow nonces;
    Command cmd;
    Rejection r = verify_command(item.find("message")->s, ring, device, now, nonces, cmd);
    std::string expect = item.find("expect")->s;
    if (std::string(rejection_name(r)) != expect)
      std::printf("keyed vector '%s': got %s, want %s\n", item.find("name")->s.c_str(),
                  rejection_name(r), expect.c_str());
    CHECK_EQ(std::string(rejection_name(r)), expect);
    if (const Json* second = item.find("second")) {
      Command again;
      Rejection r2 = verify_command(item.find("message")->s, ring, device, now, nonces, again);
      CHECK_EQ(std::string(rejection_name(r2)), second->s);
    }
    if (r == Rejection::None) CHECK_EQ(cmd.action, item.find("action")->s);
  }

  for (const Json& flow : v.find("rotation_flows")->a) {
    KeyRing ring = ring_from_json(*flow.find("initial"));
    NonceWindow nonces;
    for (const Json& step : flow.find("steps")->a) {
      Command cmd;
      Rejection r = process_command(step.find("message")->s, ring, device, now, nonces, cmd);
      std::string name = flow.find("name")->s;
      if (std::string(rejection_name(r)) != step.find("expect")->s)
        std::printf("flow '%s': got %s, want %s\n", name.c_str(), rejection_name(r),
                    step.find("expect")->s.c_str());
      CHECK_EQ(std::string(rejection_name(r)), step.find("expect")->s);
      check_ring_state(ring, *step.find("after"), name);
    }
  }

  for (const Json& item : v.find("seals")->a) {
    std::string out;
    CHECK(unseal_key(item.find("current_key_hex")->s, item.find("nonce")->s, item.find("kid")->s,
                     item.find("sealed_hex")->s, out));
    CHECK_EQ(out, item.find("new_key_hex")->s);
  }
  std::string ignored;
  CHECK(!unseal_key("zz", "n", "k", std::string(64, 'a'), ignored));  // bad sealing key
  CHECK(!unseal_key(std::string(64, '0'), "n", "k", "abcd", ignored));  // wrong sealed length

  for (const Json& item : v.find("ota")->a) {
    std::vector<Ed25519Slot> keys;
    for (const Json& k : item.find("keys")->a)
      keys.push_back({k.find("kid")->s, k.find("public_hex")->s});
    const Json* c = item.find("ctx");
    OtaContext ctx;
    ctx.halted = c->find("halted")->b;
    ctx.idle_and_safe = c->find("idle_and_safe")->b;
    ctx.current_version_code = uint32_t(c->find("current_version_code")->i);
    ctx.max_image_size = uint32_t(c->find("max_image_size")->i);
    ctx.rollback_counter = uint32_t(c->find("rollback_counter")->i);
    ctx.blocked_version_code = uint32_t(c->find("blocked_version_code")->i);
    ctx.device_id = c->find("device_id")->s;
    OtaManifest m;
    OtaDecision d = evaluate_ota(item.find("manifest")->s, item.find("signature")->s,
                                 Ed25519OtaVerifier(keys), ctx, m);
    if (std::string(ota_decision_name(d)) != item.find("expect")->s)
      std::printf("ota vector '%s': got %s, want %s\n", item.find("name")->s.c_str(),
                  ota_decision_name(d), item.find("expect")->s.c_str());
    CHECK_EQ(std::string(ota_decision_name(d)), item.find("expect")->s);
  }
}

static void test_vectors(const char* path) {
  Json v;
  CHECK(parse_json(read_file(path), v));
  if (v.type != Json::Type::Object) return;
  const std::string key = v.find("key_hex")->s;
  const std::string device = v.find("device_id")->s;
  const int64_t now = v.find("now")->i;

  for (const Json& item : v.find("canonical")->a) {
    Json parsed;
    CHECK(parse_json(item.find("input")->s, parsed));
    CHECK_EQ(canonical_json(parsed), item.find("expected")->s);
  }

  NonceWindow nonces;
  for (const Json& item : v.find("commands")->a) {
    Command cmd;
    Rejection r = verify_command(item.find("message")->s, key, device, now, nonces, cmd);
    std::string expect = item.find("expect")->s;
    if (std::string(rejection_name(r)) != expect) {
      std::printf("command vector '%s': got %s, want %s\n", item.find("name")->s.c_str(),
                  rejection_name(r), expect.c_str());
    }
    CHECK_EQ(std::string(rejection_name(r)), expect);
    if (r == Rejection::None) {
      CHECK(cmd.device_id == device);
    }
  }

  test_keyed_vectors(v, device, now);

  for (const Json& item : v.find("acks")->a) {
    const Json* in = item.find("input");
    const Json* state = in->find("state");
    const Json* reason = in->find("reason");
    std::string built = build_ack(key, in->find("device_id")->s, in->find("command_id")->s,
                                  in->find("accepted")->b, state->type == Json::Type::Bool,
                                  state->b, reason->type == Json::Type::Null ? "" : reason->s,
                                  in->find("ts")->i, in->find("kid") ? in->find("kid")->s : "");
    CHECK_EQ(built, item.find("expected")->s);
  }

  for (const Json& item : v.find("states")->a) {
    const Json* in = item.find("input");
    StateInfo info;
    info.device_id = in->find("device_id")->s;
    info.relay_on = in->find("relay_on")->b;
    info.online = in->find("online")->b;
    const Json* fw = in->find("firmware_version");
    info.firmware_version = fw->type == Json::Type::String ? fw->s : "";
    const Json* up = in->find("uptime_s");
    info.has_uptime = up->type == Json::Type::Int;
    info.uptime_s = up->i;
    const Json* rssi = in->find("rssi");
    info.has_rssi = rssi->type == Json::Type::Int;
    info.rssi = int(rssi->i);
    info.override_active = in->find("override")->b;
    info.ts = in->find("ts")->i;
    if (const Json* kid = in->find("kid")) info.kid = kid->s;
    if (const Json* sensors = in->find("sensors")) {
      for (const Json& sj : sensors->a) {
        info.sensors.push_back(
            {sj.find("name")->s, sj.find("kind")->s, sj.find("active")->b});
      }
    }
    if (const Json* timers = in->find("safety_timers")) {
      info.has_safety_timers = true;
      info.safety_timers.on_remaining_s = uint32_t(timers->find("on_remaining_s")->i);
      info.safety_timers.override_remaining_s = uint32_t(timers->find("override_remaining_s")->i);
      info.safety_timers.link_silent_s = uint32_t(timers->find("link_silent_s")->i);
    }
    CHECK_EQ(build_state_report(key, info), item.find("expected")->s);
  }
}

static void test_nonce_window() {
  NonceWindow w(3);
  w.remember("a"); w.remember("b"); w.remember("c");
  CHECK(w.seen("a"));
  w.remember("d");  // evicts the oldest
  CHECK(!w.seen("a"));
  CHECK(w.seen("d"));
}

// ------------------------------------------------------------------ safety

static SafetyConfig base_config() {
  SafetyConfig c;
  c.max_on_s = 60;
  c.link_timeout_s = 30;
  c.max_per_minute = 2;
  c.max_per_hour = 4;
  c.override_lockout_s = 100;
  return c;
}

static void test_safety() {
  uint64_t t = 1000;
  {  // boots in the fail-safe state
    Safety s(base_config(), t);
    CHECK(!s.relay_on());
    SafetyConfig c = base_config();
    c.fail_safe_state = true;
    Safety on(c, t);
    CHECK(on.relay_on());
  }
  {  // duration required, capped, and the timer turns the output off
    Safety s(base_config(), t);
    CHECK(s.command(true, 0, t) == Verdict::DurationRequired);
    CHECK(s.command(true, 3600, t) == Verdict::Accepted);
    CHECK(s.relay_on());
    CHECK(s.on_remaining_s(t) == 60);  // capped at max_on_s
    s.link_alive(t + 59000);
    CHECK(s.tick(t + 59000) == TickEvent::None);
    CHECK(s.tick(t + 60000) == TickEvent::MaxOnExpired);
    CHECK(!s.relay_on());
  }
  {  // timers reported in the heartbeat
    Safety s(base_config(), t);
    CHECK(s.link_silent_s(t) == 0 && s.override_remaining_s(t) == 0);
    s.manual_toggle(t);
    CHECK(s.override_remaining_s(t) == 100);
    CHECK(s.override_remaining_s(t + 1) == 100);  // rounds up, never reports 0 while locked
    CHECK(s.override_remaining_s(t + 100000) == 0);
    CHECK(s.link_silent_s(t + 5999) == 5);
    s.link_alive(t + 6000);
    CHECK(s.link_silent_s(t + 6000) == 0);
  }
  {  // rate limits per minute and per hour, off is never limited
    Safety s(base_config(), t);
    CHECK(s.command(true, 5, t) == Verdict::Accepted);
    CHECK(s.command(true, 5, t + 1000) == Verdict::Accepted);
    CHECK(s.command(true, 5, t + 2000) == Verdict::RateLimitMinute);
    CHECK(s.command(false, 0, t + 2000) == Verdict::Accepted);
    CHECK(s.command(true, 5, t + 61000) == Verdict::Accepted);
    CHECK(s.command(true, 5, t + 62000) == Verdict::Accepted);
    CHECK(s.command(true, 5, t + 125000) == Verdict::RateLimitHour);
    CHECK(s.command(true, 5, t + 3700000) == Verdict::Accepted);  // window slid
  }
  {  // link loss reverts to the fail-safe state once
    Safety s(base_config(), t);
    CHECK(s.command(true, 60, t) == Verdict::Accepted);
    s.link_alive(t + 1000);
    CHECK(s.tick(t + 20000) == TickEvent::None);
    CHECK(s.tick(t + 31000) == TickEvent::LinkLostFailSafe);
    CHECK(!s.relay_on());
    CHECK(s.tick(t + 90000) == TickEvent::None);
  }
  {  // manual override: toggles, locks out the cloud, and expires
    Safety s(base_config(), t);
    s.manual_toggle(t);
    CHECK(s.relay_on());
    CHECK(s.override_active(t + 1000));
    CHECK(s.command(false, 0, t + 1000) == Verdict::OverrideLockout);
    CHECK(s.command(true, 5, t + 1000) == Verdict::OverrideLockout);
    CHECK(s.relay_on());
    s.link_alive(t + 99000);
    CHECK(!s.override_active(t + 100000));
    CHECK(s.command(false, 0, t + 100000) == Verdict::Accepted);
    CHECK(!s.relay_on());
  }
  {  // a manual "on" is still bounded by the max on-time
    Safety s(base_config(), t);
    s.manual_toggle(t);
    s.link_alive(t + 59000);
    CHECK(s.tick(t + 60000) == TickEvent::MaxOnExpired);
    CHECK(!s.relay_on());
  }
  CHECK_EQ(std::string(verdict_reason(Verdict::RateLimitMinute)), "rate_limit_minute");
  CHECK_EQ(std::string(verdict_reason(Verdict::Accepted)), "");
}

// ------------------------------------------------------------------ relay, topics

static void test_relay_topics() {
  CHECK(pin_level(true, true));
  CHECK(!pin_level(true, false));
  CHECK(pin_level(false, false));
  FakeRelay r;
  r.set(true);
  CHECK(r.get());
  CHECK_EQ(device_topic("org1", "dev-1", "cmd"), "vp/org1/dev-1/cmd");
  CHECK_EQ(device_topic("org/1", "dev", "cmd"), "");
  CHECK_EQ(device_topic("org", "#", "cmd"), "");
  CHECK_EQ(device_topic("org", "", "cmd"), "");
  CHECK_EQ(device_topic("org", "+", "cmd"), "");
}

// ------------------------------------------------------------------ provisioning

static void test_provisioning() {
  ProvisioningWindow w("12345678", 0);
  CHECK(w.open(0));
  CHECK(w.submit("00000000", 1000) == SubmitResult::BadCode);
  CHECK(w.submit("12345678", 2000) == SubmitResult::Accepted);
  CHECK(!w.open(3000));  // closes on success
  CHECK(w.submit("12345678", 3000) == SubmitResult::WindowClosed);

  ProvisioningWindow timed("12345678", 0);
  CHECK(timed.open(kProvisioningWindowMs - 1));
  CHECK(!timed.open(kProvisioningWindowMs));  // 10 minutes
  CHECK(timed.submit("12345678", kProvisioningWindowMs) == SubmitResult::WindowClosed);

  ProvisioningWindow brute("12345678", 0);
  for (int i = 0; i < kMaxSetupCodeAttempts; i++) brute.submit("bad", 1000 + i);
  CHECK(brute.submit("12345678", 2000) == SubmitResult::WindowClosed);

  ResetButton b;
  CHECK(!b.update(true, 1000));
  CHECK(!b.update(true, 9999));
  CHECK(b.update(true, 11000));   // 10 s held
  CHECK(!b.update(true, 12000));  // fires once
  CHECK(!b.update(false, 13000));
  CHECK(!b.update(true, 14000));
  CHECK(!b.update(false, 15000));  // released early, no reset
  CHECK(!b.update(true, 16000));
  CHECK(!b.update(true, 25000));
}

// ------------------------------------------------------------------ ota

class AcceptAll : public SignatureVerifier {
 public:
  bool verify(const std::string&, const std::string& sig) const override { return sig == "good"; }
};

static void test_ota() {
  const std::string hash(64, 'a');
  const std::string manifest = "{\"sha256\":\"" + hash + "\",\"size\":1000,\"version_code\":5}";
  OtaContext ctx;
  ctx.idle_and_safe = true;
  ctx.current_version_code = 4;
  ctx.max_image_size = 2000;
  OtaManifest m;
  AcceptAll verifier;
  CHECK(evaluate_ota(manifest, "good", verifier, ctx, m) == OtaDecision::Accept);
  CHECK(m.version_code == 5 && m.size == 1000);
  CHECK(evaluate_ota(manifest, "bad", verifier, ctx, m) == OtaDecision::BadSignature);
  CHECK(evaluate_ota(manifest, "good", RefuseAllVerifier(), ctx, m) == OtaDecision::BadSignature);
  OtaContext halted = ctx;
  halted.halted = true;
  CHECK(evaluate_ota(manifest, "good", verifier, halted, m) == OtaDecision::Halted);
  OtaContext busy = ctx;
  busy.idle_and_safe = false;
  CHECK(evaluate_ota(manifest, "good", verifier, busy, m) == OtaDecision::NotIdle);
  OtaContext newer = ctx;
  newer.current_version_code = 5;
  CHECK(evaluate_ota(manifest, "good", verifier, newer, m) == OtaDecision::Rollback);
  OtaContext small = ctx;
  small.max_image_size = 500;
  CHECK(evaluate_ota(manifest, "good", verifier, small, m) == OtaDecision::TooLarge);
  CHECK(evaluate_ota("{\"size\":1}", "good", verifier, ctx, m) == OtaDecision::BadManifest);
  OtaManifest expected;
  expected.version_code = 5;
  expected.size = 1000;
  expected.sha256_hex = hash;
  CHECK(image_matches_manifest(expected, hash));
  CHECK(!image_matches_manifest(expected, std::string(64, 'b')));
}

static void test_keyring_persistence() {
  KeyRing ring = KeyRing::legacy(std::string(64, 'a'));
  CHECK(ring.add_hmac("k2", std::string(64, 'b')));
  CHECK(ring.add_ed25519("ed1", std::string(64, 'c')));
  CHECK(!ring.add_hmac("k2", std::string(64, 'd')));      // same id, different key
  CHECK(ring.add_hmac("k2", std::string(64, 'b')));       // retry of the same rotation
  CHECK(!ring.add_hmac("bad id", std::string(64, 'e')));  // not a valid key id
  CHECK(!ring.add_hmac("k3", "short"));
  CHECK(ring.require_ed25519);
  KeyRing back;
  CHECK(keyring_from_json(keyring_to_json(ring), back));
  CHECK_EQ(keyring_to_json(back), keyring_to_json(ring));
  CHECK(back.require_ed25519 && back.hmac.size() == 2 && back.ed25519.size() == 1);
  CHECK(!keyring_from_json("{}", back));
  CHECK(!keyring_from_json("not json", back));
  CHECK(!keyring_from_json("{\"hmac\":[],\"ed25519\":[],\"require\":false}", back));  // no key
  // At most two keys per scheme: a third pushes the oldest out.
  KeyRing r2 = KeyRing::legacy(std::string(64, 'a'));
  CHECK(r2.add_hmac("k2", std::string(64, 'b')) && r2.add_hmac("k3", std::string(64, 'c')));
  CHECK(r2.hmac.size() == 2 && r2.hmac[0].kid == "k2" && r2.hmac[1].kid == "k3");
}

// ------------------------------------------------------------------ OTA state machine

static void test_ota_state() {
  // Happy path: download, hash ok, boot the new slot, confirm.
  OtaRecord rec;
  rec.active_slot = 0;
  rec.active_version = 4;
  rec.rollback_counter = 1;
  CHECK(ota_begin(rec, 5, 2));
  CHECK(rec.target_slot == 1 && rec.phase == OtaPhase::Downloading);
  CHECK(!ota_begin(rec, 6, 2));  // one update at a time
  CHECK(ota_download_done(rec, true));
  CHECK(ota_on_boot(rec, 1, 1000) == OtaAction::None);
  CHECK(rec.phase == OtaPhase::Confirming);
  CHECK(ota_tick(rec, 1000 + kConfirmWindowMs - 1) == OtaAction::None);
  CHECK(ota_confirm_healthy(rec));
  CHECK(rec.active_slot == 1 && rec.active_version == 5 && rec.rollback_counter == 2);
  CHECK(rec.phase == OtaPhase::Idle && rec.blocked_version_code == 0);
  CHECK(!ota_confirm_healthy(rec));  // nothing to confirm

  // A hash mismatch leaves the running image alone.
  OtaRecord bad;
  CHECK(ota_begin(bad, 5, 2));
  CHECK(!ota_download_done(bad, false));
  CHECK(bad.phase == OtaPhase::Idle && bad.active_slot == 0 && bad.target_slot == kNoSlot);

  // The bootloader fell back to the old slot: roll back and block the build.
  OtaRecord fell;
  CHECK(ota_begin(fell, 5, 2) && ota_download_done(fell, true));
  CHECK(ota_on_boot(fell, 0, 10) == OtaAction::SwitchToActiveAndReboot);
  CHECK(fell.phase == OtaPhase::Idle && fell.blocked_version_code == 5 && fell.active_slot == 0);
  CHECK(ota_on_boot(fell, 0, 20) == OtaAction::None);

  // The new image never confirms in time.
  OtaRecord slow;
  CHECK(ota_begin(slow, 5, 2) && ota_download_done(slow, true));
  CHECK(ota_on_boot(slow, 1, 0) == OtaAction::None);
  CHECK(ota_tick(slow, kConfirmWindowMs) == OtaAction::SwitchToActiveAndReboot);
  CHECK(slow.blocked_version_code == 5 && slow.active_version == 0 && slow.active_slot == 0);

  // The new image keeps resetting before it confirms.
  OtaRecord loop;
  CHECK(ota_begin(loop, 5, 2) && ota_download_done(loop, true));
  CHECK(ota_on_boot(loop, 1, 0) == OtaAction::None);
  CHECK(ota_on_boot(loop, 1, 100) == OtaAction::None);
  CHECK(ota_on_boot(loop, 1, 200) == OtaAction::SwitchToActiveAndReboot);
  CHECK(loop.blocked_version_code == 5);

  // Power loss in the middle of a download: the half written slot is never booted.
  OtaRecord cut;
  CHECK(ota_begin(cut, 5, 2));
  CHECK(ota_on_boot(cut, 0, 0) == OtaAction::None);
  CHECK(cut.phase == OtaPhase::Idle && cut.target_slot == kNoSlot);

  // Anti-rollback: the counter never goes down, and a later confirmed build clears the block.
  OtaRecord counter;
  counter.rollback_counter = 7;
  CHECK(ota_begin(counter, 9, 3) && ota_download_done(counter, true));
  CHECK(ota_on_boot(counter, 1, 0) == OtaAction::None && ota_confirm_healthy(counter));
  CHECK(counter.rollback_counter == 7);
}

// ------------------------------------------------------------------ BLE layout

static void test_ble_layout(const char* path) {
  Json v;
  CHECK(parse_json(read_file(path), v));
  const Json* ch = v.find("characteristics");
  CHECK_EQ(std::string(kBleServiceUuid), v.find("service")->s);
  CHECK_EQ(std::string(kBleSetupCodeUuid), ch->find("setup_code")->s);
  CHECK_EQ(std::string(kBleProvisionUuid), ch->find("provision")->s);
  CHECK_EQ(std::string(kBleStatusUuid), ch->find("status")->s);
  CHECK_EQ(std::string(kBleReportUuid), ch->find("report")->s);
  CHECK_EQ(std::string(kBleStatusOk), v.find("status_ok")->s);
  CHECK(int64_t(kBleChunk) == v.find("chunk")->i);
  CHECK(int64_t(kBleMaxReportBytes) == v.find("max_report_bytes")->i);
  CHECK(int64_t(kBleMaxProvisionBytes) == v.find("max_provision_bytes")->i);
  for (const Json& item : v.find("chunk_sizes")->a) {
    std::vector<size_t> got = ble_chunk_sizes(size_t(item.find("total")->i));
    const Json* want = item.find("sizes");
    CHECK(got.size() == want->a.size());
    for (size_t n = 0; n < got.size() && n < want->a.size(); n++) {
      CHECK(int64_t(got[n]) == want->a[n].i);
    }
  }
  CHECK(ble_report_fits(std::string(kBleMaxReportBytes, 'x')));
  CHECK(!ble_report_fits(std::string(kBleMaxReportBytes + 1, 'x')));

  {  // provisioning session: code first, chunked payload, status ok only when complete
    std::string payload = "{\"ssid\":\"net\",\"pass\":\"" + std::string(300, 'p') + "\"}";
    BleProvisionSession s("123456", 0);
    CHECK_EQ(s.status(), "denied");
    CHECK(!s.write_provision(payload.substr(0, 10)));  // refused before the code
    CHECK(!s.write_setup_code("000000", 1000));
    CHECK_EQ(s.status(), "denied");
    CHECK(s.write_setup_code("123456", 2000));
    size_t pos = 0;
    for (size_t size : ble_chunk_sizes(payload.size())) {
      CHECK_EQ(s.status(), "wait");
      CHECK(s.write_provision(payload.substr(pos, size)));
      pos += size;
    }
    CHECK_EQ(s.status(), kBleStatusOk);
    CHECK_EQ(s.payload(), payload);
  }
  {  // too many wrong codes lock the session; oversize payload fails it
    BleProvisionSession s("123456", 0);
    for (int n = 0; n < kMaxSetupCodeAttempts; n++) CHECK(!s.write_setup_code("bad", 10));
    CHECK(!s.write_setup_code("123456", 20));
    BleProvisionSession big("123456", 0);
    CHECK(big.write_setup_code("123456", 5));
    bool refused = false;
    for (int n = 0; n < 10 && !refused; n++) refused = !big.write_provision(std::string(180, 'a'));
    CHECK(refused);
    CHECK_EQ(big.status(), "error");
  }
}

int main(int argc, char** argv) {
  const char* vectors = argc > 1 ? argv[1] : "apps/firmware/test/vectors.json";
  test_sha_hmac();
  test_json();
  test_vectors(vectors);
  test_ble_layout(argc > 2 ? argv[2] : "apps/firmware/test/ble_layout.json");
  test_nonce_window();
  test_safety();
  test_relay_topics();
  test_provisioning();
  test_ota();
  test_keyring_persistence();
  test_ota_state();
  std::printf("%d checks, %d failures\n", checks, failures);
  return failures == 0 ? 0 : 1;
}
