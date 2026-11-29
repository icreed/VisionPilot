#include "config_store.h"

#include <Preferences.h>
#include <esp_system.h>

namespace vp {

namespace {
const char* kNs = "vp";

std::string get(Preferences& p, const char* key) {
  return std::string(p.getString(key, "").c_str());
}
}  // namespace

bool load_config(DeviceConfig& cfg) {
  Preferences p;
  if (!p.begin(kNs, true)) return false;
  cfg.wifi_ssid = get(p, "ssid");
  cfg.wifi_password = get(p, "wpass");
  cfg.org_id = get(p, "org");
  cfg.device_id = get(p, "dev");
  cfg.mqtt_host = get(p, "mhost");
  cfg.mqtt_port = p.getUShort("mport", 8883);
  cfg.mqtt_username = get(p, "muser");
  cfg.mqtt_password = get(p, "mpass");
  cfg.signing_key_hex = get(p, "skey");
  cfg.keyring_json = get(p, "keys");
  cfg.fail_safe_state = p.getBool("failsafe", false);
  uint32_t max_on = p.getUInt("maxon", 300);
  cfg.max_on_s = (max_on == 0 || max_on > kAbsoluteMaxOnSeconds) ? 300 : max_on;
  p.end();
  return true;
}

bool save_config(const DeviceConfig& cfg) {
  Preferences p;
  if (!p.begin(kNs, false)) return false;
  p.putString("ssid", cfg.wifi_ssid.c_str());
  p.putString("wpass", cfg.wifi_password.c_str());
  p.putString("org", cfg.org_id.c_str());
  p.putString("dev", cfg.device_id.c_str());
  p.putString("mhost", cfg.mqtt_host.c_str());
  p.putUShort("mport", cfg.mqtt_port);
  p.putString("muser", cfg.mqtt_username.c_str());
  p.putString("mpass", cfg.mqtt_password.c_str());
  p.putString("skey", cfg.signing_key_hex.c_str());
  p.putString("keys", cfg.keyring_json.c_str());
  p.putBool("failsafe", cfg.fail_safe_state);
  p.putUInt("maxon", cfg.max_on_s);
  p.end();
  return true;
}

void wipe_config() {
  Preferences p;
  if (!p.begin(kNs, false)) return;
  const char* keys[] = {"ssid", "wpass", "org", "dev", "mhost", "mport", "muser", "mpass", "skey", "keys"};
  for (const char* k : keys) p.remove(k);
  p.end();
}

std::string setup_code() {
  Preferences p;
  p.begin(kNs, false);
  std::string code = get(p, "setup");
  if (code.empty()) {
    // 8 digits from the hardware RNG.
    char buf[16];
    snprintf(buf, sizeof(buf), "%08u", (unsigned)(esp_random() % 100000000u));
    code = buf;
    p.putString("setup", code.c_str());
  }
  p.end();
  return code;
}

uint32_t stored_version_code() {
  Preferences p;
  p.begin(kNs, true);
  uint32_t v = p.getUInt("vcode", 0);
  p.end();
  return v;
}

void store_version_code(uint32_t value) {
  Preferences p;
  p.begin(kNs, false);
  p.putUInt("vcode", value);
  p.end();
}

}  // namespace vp
