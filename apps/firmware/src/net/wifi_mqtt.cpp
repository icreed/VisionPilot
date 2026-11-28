#include "wifi_mqtt.h"

#include <Arduino.h>
#include <PubSubClient.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <time.h>

#include "../config/ca_cert.h"
#include "topics.h"

namespace vp {

namespace {
WiFiClientSecure tls;
PubSubClient mqtt(tls);
Network* self = nullptr;
}  // namespace

void Network::begin(MessageHandler on_command) {
  self = this;
  handler_ = on_command;
  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  WiFi.begin(cfg_.wifi_ssid.c_str(), cfg_.wifi_password.c_str());
  configTime(0, 0, "pool.ntp.org", "time.google.com");
  // The CA is pinned. With no CA embedded the client never connects: no setInsecure().
  tls.setCACert(kBrokerCaPem);
  mqtt.setServer(cfg_.mqtt_host.c_str(), cfg_.mqtt_port);
  mqtt.setBufferSize(1024);
  mqtt.setKeepAlive(30);
  mqtt.setCallback([](char*, uint8_t* payload, unsigned int length) {
    if (self && self->handler_) self->handler_(std::string(reinterpret_cast<char*>(payload), length));
  });
}

int64_t Network::epoch() const {
  time_t now = time(nullptr);
  return now < 1700000000 ? 0 : int64_t(now);  // before late 2023 means SNTP has not synced
}

int Network::rssi() const { return WiFi.status() == WL_CONNECTED ? WiFi.RSSI() : 0; }

bool Network::connected() { return mqtt.connected(); }

bool Network::connect_broker() {
  if (kBrokerCaPem[0] == '\0') return false;
  if (WiFi.status() != WL_CONNECTED || epoch() == 0) return false;  // TLS needs a valid clock
  std::string lwt = device_topic(cfg_.org_id, cfg_.device_id, "lwt");
  std::string cmd = device_topic(cfg_.org_id, cfg_.device_id, "cmd");
  if (lwt.empty() || cmd.empty()) return false;
  // Last will: the broker publishes "offline" on an unclean disconnect.
  bool ok = mqtt.connect(cfg_.device_id.c_str(), cfg_.mqtt_username.c_str(),
                         cfg_.mqtt_password.c_str(), lwt.c_str(), 1, false, "offline");
  if (!ok) return false;
  mqtt.subscribe(cmd.c_str(), 1);
  mqtt.publish(lwt.c_str(), "online", false);
  return true;
}

bool Network::loop() {
  if (mqtt.connected()) {
    mqtt.loop();
    backoff_ms_ = 2000;
    return true;
  }
  unsigned long now = millis();
  if (now >= next_attempt_ms_) {
    if (!connect_broker()) {
      backoff_ms_ = backoff_ms_ * 2 > 60000 ? 60000 : backoff_ms_ * 2;
      next_attempt_ms_ = now + backoff_ms_;
    }
  }
  return mqtt.connected();
}

bool Network::publish(const char* leaf, const std::string& payload, bool retain) {
  std::string topic = device_topic(cfg_.org_id, cfg_.device_id, leaf);
  if (topic.empty() || !mqtt.connected()) return false;
  return mqtt.publish(topic.c_str(), reinterpret_cast<const uint8_t*>(payload.data()),
                      payload.size(), retain);
}

}  // namespace vp
