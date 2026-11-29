// SHA-512 (FIPS 180-4). Pure C++, host-testable. Needed by Ed25519 verification (RFC 8032).
#pragma once

#include <cstddef>
#include <cstdint>
#include <string>

namespace vp {

// Writes 64 bytes.
void sha512(const uint8_t* data, size_t len, uint8_t out[64]);
std::string sha512_hex(const std::string& data);

}  // namespace vp
