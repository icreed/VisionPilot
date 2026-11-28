// Host unit tests for the pure firmware modules. No framework: a failed CHECK is counted and
// printed, and the process exits non-zero. Run with `make firmware-test`.
#include <cstdio>
#include <fstream>
#include <sstream>

#include "../src/ble/ble_layout.h"
#include "../src/ota/ota_policy.h"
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

  for (const Json& item : v.find("acks")->a) {
    const Json* in = item.find("input");
    const Json* state = in->find("state");
    const Json* reason = in->find("reason");
    std::string built = build_ack(key, in->find("device_id")->s, in->find("command_id")->s,
                                  in->find("accepted")->b, state->type == Json::Type::Bool,
                                  state->b, reason->type == Json::Type::Null ? "" : reason->s,
                                  in->find("ts")->i);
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
  CHECK(image_matches_manifest(m.version_code ? OtaManifest{5, 1000, hash} : m, hash));
  CHECK(!image_matches_manifest(OtaManifest{5, 1000, hash}, std::string(64, 'b')));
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
  std::printf("%d checks, %d failures\n", checks, failures);
  return failures == 0 ? 0 : 1;
}
