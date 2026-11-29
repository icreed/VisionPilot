#include "provisioning_ap.h"

#include <Arduino.h>
#include <HTTPClient.h>
#include <WebServer.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>

#include "../config/ca_cert.h"
#include "../config/config_store.h"
#include "../protocol/json.h"
#include "../protocol/keyring.h"
#include "provisioning.h"

namespace vp {

namespace {

const char* kForm =
    "<!doctype html><meta name=viewport content='width=device-width'><title>VisionPilot setup</title>"
    "<h3>VisionPilot device setup</h3><form method=post action=/setup>"
    "Setup code (printed on the unit)<br><input name=code autocomplete=off><br>"
    "Wi-Fi name<br><input name=ssid><br>Wi-Fi password<br><input name=pass type=password><br>"
    "Claim token from the app<br><input name=token autocomplete=off><br><br>"
    "<button>Save</button></form>";

// Exchanges the one-time claim token for broker credentials. Done over HTTPS from the home
// network after Wi-Fi is up, so the long-lived secrets never cross the open setup AP.
bool claim(DeviceConfig& cfg, const std::string& token) {
  if (kApiCaPem[0] == '\0') return false;
  WiFiClientSecure client;
  client.setCACert(kApiCaPem);
  HTTPClient http;
  std::string url = std::string(VP_API_BASE) + "/api/devices/claim";
  if (!http.begin(client, url.c_str())) return false;
  http.addHeader("Content-Type", "application/json");
  Json body = Json::object();
  body.set("token", Json::string(token));
  int code = http.POST(canonical_json(body).c_str());
  std::string payload = code == 200 ? std::string(http.getString().c_str()) : "";
  http.end();
  if (code != 200) return false;

  Json root;
  if (!parse_json(payload, root)) return false;
  auto text = [&](const char* key) {
    const Json* v = root.find(key);
    return v && v->type == Json::Type::String ? v->s : std::string();
  };
  cfg.device_id = text("deviceId");
  cfg.org_id = text("orgId");
  cfg.mqtt_username = text("mqttUsername");
  cfg.mqtt_password = text("mqttPassword");
  cfg.signing_key_hex = text("signingKey");
  // Present only when the platform issues Ed25519 commands for this device.
  cfg.keyring_json.clear();
  if (!text("commandPublicKey").empty()) {
    KeyRing ring = KeyRing::legacy(cfg.signing_key_hex);
    if (ring.add_ed25519(text("commandKeyId"), text("commandPublicKey")))
      cfg.keyring_json = keyring_to_json(ring);
  }
  // brokerUrl looks like mqtts://host:8883
  std::string broker = text("brokerUrl");
  size_t scheme = broker.find("://");
  std::string hostport = scheme == std::string::npos ? broker : broker.substr(scheme + 3);
  size_t colon = hostport.rfind(':');
  cfg.mqtt_host = colon == std::string::npos ? hostport : hostport.substr(0, colon);
  cfg.mqtt_port = colon == std::string::npos ? 8883 : uint16_t(atoi(hostport.c_str() + colon + 1));
  return cfg.provisioned() || (!cfg.device_id.empty() && !cfg.mqtt_host.empty() && !cfg.signing_key_hex.empty());
}

}  // namespace

bool run_ap_provisioning(DeviceConfig& cfg) {
  std::string code = setup_code();
  ProvisioningWindow window(code, millis());

  // The AP password is the setup code, so only someone holding the unit can join.
  char ssid[32];
  snprintf(ssid, sizeof(ssid), "VisionPilot-%04X", (unsigned)(ESP.getEfuseMac() & 0xFFFF));
  WiFi.mode(WIFI_AP);
  WiFi.softAP(ssid, code.c_str());

  WebServer server(80);
  bool done = false;
  server.on("/", HTTP_GET, [&]() { server.send(200, "text/html", kForm); });
  server.on("/setup", HTTP_POST, [&]() {
    SubmitResult r = window.submit(server.arg("code").c_str(), millis());
    if (r != SubmitResult::Accepted) {
      server.send(r == SubmitResult::BadCode ? 403 : 410, "text/plain", "Not accepted");
      return;
    }
    DeviceConfig next = cfg;
    next.wifi_ssid = server.arg("ssid").c_str();
    next.wifi_password = server.arg("pass").c_str();
    server.send(200, "text/plain", "Connecting. You can close this page.");
    delay(300);
    // Join the home network (AP and STA together) and claim.
    WiFi.mode(WIFI_AP_STA);
    WiFi.begin(next.wifi_ssid.c_str(), next.wifi_password.c_str());
    for (int i = 0; i < 40 && WiFi.status() != WL_CONNECTED; i++) delay(500);
    if (WiFi.status() == WL_CONNECTED && claim(next, server.arg("token").c_str())) {
      cfg = next;
      save_config(cfg);
      done = true;
    }
  });
  server.begin();
  while (window.open(millis()) && !done) {
    server.handleClient();
    delay(5);
  }
  server.stop();
  WiFi.softAPdisconnect(true);
  return done;
}

}  // namespace vp
