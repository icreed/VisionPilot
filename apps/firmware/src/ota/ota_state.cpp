#include "ota_state.h"

namespace vp {

namespace {

OtaAction rollback(OtaRecord& rec) {
  rec.blocked_version_code = rec.target_version;
  rec.phase = OtaPhase::Idle;
  rec.target_slot = kNoSlot;
  rec.target_version = 0;
  rec.target_counter = 0;
  rec.boot_attempts = 0;
  rec.confirm_deadline_ms = 0;
  return OtaAction::SwitchToActiveAndReboot;
}

void abort_to_idle(OtaRecord& rec) {
  rec.phase = OtaPhase::Idle;
  rec.target_slot = kNoSlot;
  rec.target_version = 0;
  rec.target_counter = 0;
  rec.boot_attempts = 0;
}

}  // namespace

bool ota_begin(OtaRecord& rec, uint32_t version_code, uint32_t rollback_counter) {
  if (rec.phase != OtaPhase::Idle) return false;
  rec.phase = OtaPhase::Downloading;
  rec.target_slot = rec.active_slot == 0 ? 1 : 0;
  rec.target_version = version_code;
  rec.target_counter = rollback_counter;
  rec.boot_attempts = 0;
  return true;
}

bool ota_download_done(OtaRecord& rec, bool hash_ok) {
  if (rec.phase != OtaPhase::Downloading) return false;
  if (!hash_ok) {
    abort_to_idle(rec);
    return false;
  }
  rec.phase = OtaPhase::PendingBoot;
  rec.boot_attempts = 0;
  return true;
}

OtaAction ota_on_boot(OtaRecord& rec, uint8_t booted_slot, uint64_t now_ms) {
  switch (rec.phase) {
    case OtaPhase::Downloading:
      // Power loss mid download: the partially written slot is never booted.
      abort_to_idle(rec);
      return booted_slot == rec.active_slot ? OtaAction::None
                                            : OtaAction::SwitchToActiveAndReboot;
    case OtaPhase::PendingBoot:
    case OtaPhase::Confirming:
      if (booted_slot != rec.target_slot) return rollback(rec);  // bootloader fell back
      if (rec.boot_attempts >= kMaxBootAttempts) return rollback(rec);
      rec.boot_attempts++;
      rec.phase = OtaPhase::Confirming;
      rec.confirm_deadline_ms = now_ms + kConfirmWindowMs;
      return OtaAction::None;
    case OtaPhase::Idle:
      // Running a slot that is not the confirmed one while idle means a failed switch.
      return booted_slot == rec.active_slot ? OtaAction::None
                                            : OtaAction::SwitchToActiveAndReboot;
  }
  return OtaAction::None;
}

bool ota_confirm_healthy(OtaRecord& rec) {
  if (rec.phase != OtaPhase::Confirming) return false;
  rec.active_slot = rec.target_slot;
  rec.active_version = rec.target_version;
  if (rec.target_counter > rec.rollback_counter) rec.rollback_counter = rec.target_counter;
  rec.blocked_version_code = 0;
  abort_to_idle(rec);
  return true;
}

OtaAction ota_tick(OtaRecord& rec, uint64_t now_ms) {
  if (rec.phase == OtaPhase::Confirming && now_ms >= rec.confirm_deadline_ms) return rollback(rec);
  return OtaAction::None;
}

}  // namespace vp
