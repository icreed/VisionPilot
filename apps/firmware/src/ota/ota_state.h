// Dual partition OTA state machine. Pure logic, host tested; the Arduino glue persists
// `OtaRecord` in NVS and performs the partition switch the returned action asks for.
//
// Flow: Idle -> Downloading -> PendingBoot (image written and hash checked) -> reboot ->
// Confirming (running the new image, waiting for the cloud to see a signed heartbeat) ->
// Idle with the new image active. Any failure on the way keeps, or returns to, the old image:
//
//   download or hash failure          -> Idle, active image untouched
//   bootloader fell back / wrong slot -> rollback
//   reset while still unconfirmed     -> rollback after kMaxBootAttempts boots
//   confirmation window elapsed       -> rollback
//
// A rolled back build is remembered (`blocked_version_code`) so the same manifest is not
// tried again, and the anti-rollback counter only moves up, on confirmation.
#pragma once

#include <cstdint>

namespace vp {

enum class OtaPhase : uint8_t { Idle = 0, Downloading = 1, PendingBoot = 2, Confirming = 3 };

enum class OtaAction { None, SwitchToActiveAndReboot };

const uint8_t kNoSlot = 255;
const uint8_t kMaxBootAttempts = 2;                  // boots of an unconfirmed image
const uint64_t kConfirmWindowMs = 5ull * 60 * 1000;  // time to report healthy

struct OtaRecord {
  OtaPhase phase = OtaPhase::Idle;
  uint8_t active_slot = 0;          // the confirmed image: 0 or 1
  uint8_t target_slot = kNoSlot;    // slot being written or trial booted
  uint32_t active_version = 0;
  uint32_t target_version = 0;
  uint32_t target_counter = 0;      // rollback_counter of the target manifest
  uint32_t rollback_counter = 0;    // highest confirmed security version
  uint32_t blocked_version_code = 0;
  uint8_t boot_attempts = 0;
  uint64_t confirm_deadline_ms = 0;
};

// Start writing `version`/`counter` into the inactive slot. False unless Idle.
bool ota_begin(OtaRecord& rec, uint32_t version_code, uint32_t rollback_counter);

// Download finished. `hash_ok` is the image_matches_manifest result. A bad hash aborts and
// leaves the active image alone. Returns true when a reboot into the new image should follow.
bool ota_download_done(OtaRecord& rec, bool hash_ok);

// Called at every boot. `booted_slot` is the slot actually running. The returned action says
// whether the glue must switch the boot partition back and reboot.
OtaAction ota_on_boot(OtaRecord& rec, uint8_t booted_slot, uint64_t now_ms);

// The cloud saw a signed heartbeat from the new image. Makes it permanent.
bool ota_confirm_healthy(OtaRecord& rec);

// Periodic. Rolls back when the confirmation window has elapsed.
OtaAction ota_tick(OtaRecord& rec, uint64_t now_ms);

}  // namespace vp
