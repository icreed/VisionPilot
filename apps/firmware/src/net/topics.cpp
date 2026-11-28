#include "topics.h"

namespace vp {

bool safe_topic_id(const std::string& id) {
  if (id.empty() || id.size() > 64) return false;
  for (char c : id) {
    bool ok = (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') ||
              c == '_' || c == '-';
    if (!ok) return false;
  }
  return true;
}

std::string device_topic(const std::string& org, const std::string& device, const char* leaf) {
  if (!safe_topic_id(org) || !safe_topic_id(device)) return "";
  return "vp/" + org + "/" + device + "/" + leaf;
}

}  // namespace vp
