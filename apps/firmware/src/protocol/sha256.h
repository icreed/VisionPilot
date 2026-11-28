// SHA-256 and HMAC-SHA256. Pure C++, no platform includes, so it builds on the host.
#pragma once

#include <cstddef>
#include <cstdint>
#include <string>

namespace vp {

class Sha256 {
 public:
  Sha256();
  void update(const uint8_t* data, size_t len);
  void update(const std::string& s) { update(reinterpret_cast<const uint8_t*>(s.data()), s.size()); }
  // Writes 32 bytes. The object must not be reused afterwards.
  void finish(uint8_t out[32]);

 private:
  void block(const uint8_t* p);
  uint32_t h_[8];
  uint8_t buf_[64];
  size_t buf_len_;
  uint64_t total_;
};

std::string sha256_hex(const std::string& data);
std::string hmac_sha256_hex(const std::string& key, const std::string& message);
std::string to_hex(const uint8_t* data, size_t len);
// Decodes lowercase or uppercase hex. Returns false on odd length or a bad digit.
bool from_hex(const std::string& hex, std::string& out);
// Compares without exiting early on the first differing byte.
bool constant_time_equals(const std::string& a, const std::string& b);

}  // namespace vp
