// NimBLE-Arduino glue. UNVERIFIED: never compiled or run on hardware. Needs
// `h2zero/NimBLE-Arduino` in lib_deps (see README).
#include "ble_gatt.h"

#include <Arduino.h>
#include <NimBLEDevice.h>

#include <memory>

#include "ble_layout.h"

namespace vp {

namespace {

std::unique_ptr<BleProvisionSession> session;
std::string g_code;
std::function<void(const std::string&)> g_on_payload;
std::function<std::string()> g_report;
NimBLECharacteristic* status_char = nullptr;
NimBLECharacteristic* report_char = nullptr;

void refresh_status() { status_char->setValue(session->status()); }

class ServerCallbacks : public NimBLEServerCallbacks {
  void onConnect(NimBLEServer*) override {
    // A fresh session per connection: the wrong-code counter does not carry over, but the
    // radio is only advertised while the provisioning window is open.
    session.reset(new BleProvisionSession(g_code, millis()));
    refresh_status();
  }
  void onDisconnect(NimBLEServer*) override { NimBLEDevice::startAdvertising(); }
};

class SetupCodeCallbacks : public NimBLECharacteristicCallbacks {
  void onWrite(NimBLECharacteristic* c) override {
    if (session) session->write_setup_code(c->getValue(), millis());
    if (session) refresh_status();
  }
};

class ProvisionCallbacks : public NimBLECharacteristicCallbacks {
  void onWrite(NimBLECharacteristic* c) override {
    if (!session) return;
    session->write_provision(c->getValue());
    refresh_status();
    if (session->complete() && g_on_payload) g_on_payload(session->payload());
  }
};

class ReportCallbacks : public NimBLECharacteristicCallbacks {
  void onRead(NimBLECharacteristic* c) override {
    std::string body = g_report ? g_report() : std::string();
    if (!ble_report_fits(body)) body.clear();
    c->setValue(body);
  }
};

}  // namespace

void ble_start(const std::string& device_name, const std::string& setup_code,
               std::function<void(const std::string&)> on_payload,
               std::function<std::string()> report) {
  g_code = setup_code;
  g_on_payload = on_payload;
  g_report = report;
  NimBLEDevice::init(device_name);
  NimBLEServer* server = NimBLEDevice::createServer();
  server->setCallbacks(new ServerCallbacks());
  NimBLEService* svc = server->createService(kBleServiceUuid);
  NimBLECharacteristic* code = svc->createCharacteristic(kBleSetupCodeUuid, NIMBLE_PROPERTY::WRITE);
  code->setCallbacks(new SetupCodeCallbacks());
  NimBLECharacteristic* prov = svc->createCharacteristic(kBleProvisionUuid, NIMBLE_PROPERTY::WRITE);
  prov->setCallbacks(new ProvisionCallbacks());
  status_char = svc->createCharacteristic(kBleStatusUuid, NIMBLE_PROPERTY::READ);
  report_char = svc->createCharacteristic(kBleReportUuid, NIMBLE_PROPERTY::READ);
  report_char->setCallbacks(new ReportCallbacks());
  svc->start();
  NimBLEAdvertising* adv = NimBLEDevice::getAdvertising();
  adv->addServiceUUID(kBleServiceUuid);
  adv->start();
}

void ble_stop() {
  NimBLEDevice::getAdvertising()->stop();
  NimBLEDevice::deinit(true);
}

}  // namespace vp
