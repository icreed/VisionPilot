// Device key ring: the keys the firmware verifies cloud commands with, and the rotation rules.
// Mirrors packages/core visionpilot_core.devices.command_keys.DeviceKeyRing.
//
// A device holds at most two keys per scheme: the current one and a pending one. A `key.rotate`
// command (accepted only through the signed channel) installs the pending key. Both verify
// until the first command signed with the newer key arrives, which proves the platform adopted
// it, and then the older key retires. Once an Ed25519 public key is installed the device
// refuses HMAC commands for good, so a leaked shared key cannot force a downgrade.
#pragma once

#include <string>
#include <vector>

namespace vp {

const size_t kMaxKeySlots = 2;

struct HmacSlot {
  std::string kid;  // empty: the legacy key that has no id
  std::string key_hex;
};

struct Ed25519Slot {
  std::string kid;
  std::string public_hex;
};

class KeyRing {
 public:
  std::vector<HmacSlot> hmac;
  std::vector<Ed25519Slot> ed25519;
  bool require_ed25519 = false;

  static KeyRing legacy(const std::string& key_hex);

  // Newest HMAC key, the one reports are signed with. Null when none.
  const HmacSlot* signing_hmac() const { return hmac.empty() ? nullptr : &hmac.back(); }

  // Install a pending key. A retry with the same kid and key succeeds without a change.
  bool add_hmac(const std::string& kid, const std::string& key_hex);
  bool add_ed25519(const std::string& kid, const std::string& public_hex);

  // A command verified with this key. When it is the newest, older keys retire.
  void note_verified(const std::string& alg, const std::string& kid);
};

// Persistence in NVS. Parsing refuses anything that is not a well formed ring.
std::string keyring_to_json(const KeyRing& ring);
bool keyring_from_json(const std::string& json, KeyRing& out);

bool valid_kid(const std::string& kid);

// Reverses the cloud's seal_key: XOR with HMAC-SHA256(sealing key, "vp-key-seal|nonce|kid").
// Returns false when the sealed value is not 64 hex chars. `out_hex` is the 64 char key.
bool unseal_key(const std::string& sealing_key_hex, const std::string& nonce,
                const std::string& kid, const std::string& sealed_hex, std::string& out_hex);

}  // namespace vp
