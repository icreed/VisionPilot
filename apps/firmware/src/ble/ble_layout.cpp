#include "ble_layout.h"

#include "../protocol/json.h"

namespace vp {

std::vector<size_t> ble_chunk_sizes(size_t total) {
  std::vector<size_t> sizes;
  for (size_t start = 0; start < total; start += kBleChunk) {
    size_t left = total - start;
    sizes.push_back(left < kBleChunk ? left : kBleChunk);
  }
  return sizes;
}

bool ble_report_fits(const std::string& report) { return report.size() <= kBleMaxReportBytes; }

bool BleProvisionSession::write_setup_code(const std::string& code, uint64_t now_ms) {
  if (authorised_) return true;
  authorised_ = window_.submit(code, now_ms) == SubmitResult::Accepted;
  return authorised_;
}

bool BleProvisionSession::write_provision(const std::string& chunk) {
  if (!authorised_ || failed_ || chunk.size() > kBleChunk) return false;
  if (payload_.size() + chunk.size() > kBleMaxProvisionBytes) {
    failed_ = true;
    payload_.clear();
    return false;
  }
  payload_ += chunk;
  Json parsed;
  complete_ = parse_json(payload_, parsed) && parsed.type == Json::Type::Object;
  return true;
}

std::string BleProvisionSession::status() const {
  if (!authorised_) return "denied";
  if (failed_) return "error";
  return complete_ ? kBleStatusOk : "wait";
}

}  // namespace vp
