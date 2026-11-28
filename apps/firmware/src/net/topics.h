// MQTT topic layout `vp/{org}/{device}/{leaf}`, matching packages/core devices/topics.py.
#pragma once

#include <string>

namespace vp {

// Ids must be 1 to 64 characters of [A-Za-z0-9_-]. Anything else could add topic levels or
// wildcards, so it is refused rather than escaped.
bool safe_topic_id(const std::string& id);
// Returns an empty string when an id is unsafe.
std::string device_topic(const std::string& org, const std::string& device, const char* leaf);

}  // namespace vp
