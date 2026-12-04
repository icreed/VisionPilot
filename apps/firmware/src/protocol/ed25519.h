// Ed25519 signature verification (RFC 8032), verify only. Pure C++, host-testable.
//
// The field and group arithmetic follows TweetNaCl (D. J. Bernstein et al., public domain);
// see THIRD_PARTY.md. Differences from TweetNaCl: the scalar S is rejected unless it is below
// the group order L (RFC 8032 section 5.1.7, removes signature malleability), and the API takes
// hex strings so it fits the protocol layer. Constants were generated, not copied, and the
// implementation is checked against the RFC 8032 test vectors and against the Python
// `cryptography` library through the shared vectors.
#pragma once

#include <cstddef>
#include <cstdint>
#include <string>

namespace vp {

// `public_key` is 32 bytes, `signature` 64 bytes. Returns true only for a valid signature.
bool ed25519_verify(const uint8_t* message, size_t message_len, const uint8_t signature[64],
                    const uint8_t public_key[32]);

// Hex convenience: 64 hex chars for the key, 128 for the signature. False on any bad input.
bool ed25519_verify_hex(const std::string& message, const std::string& signature_hex,
                        const std::string& public_key_hex);

}  // namespace vp
