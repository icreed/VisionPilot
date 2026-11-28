// Root CA used to validate the MQTT broker and the API. Replace with your CA before flashing.
// The firmware refuses to connect while these are empty (fail closed, no insecure fallback).
#pragma once

namespace vp {
static const char kBrokerCaPem[] = "";
static const char kApiCaPem[] = "";
}  // namespace vp
