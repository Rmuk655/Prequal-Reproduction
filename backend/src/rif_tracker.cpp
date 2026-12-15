#include "rif_tracker.h"
#include <algorithm>
#include <limits>
#include <stdexcept>
#include <vector>

namespace backend {
uint32_t RifTracker::admit() {
  std::lock_guard<std::mutex> lock(mutex_);
  if (rif_ == std::numeric_limits<uint32_t>::max())
    throw std::runtime_error("RIF overflow");
  return ++rif_;
}

void RifTracker::expire(Clock::time_point now) {
  while (!samples_.empty() &&
         (samples_.size() > 4096 || now - samples_.front().time > history_))
    samples_.pop_front();
}

void RifTracker::complete(uint32_t admission_rif, uint64_t latency_us, Clock::time_point now) {
  std::lock_guard<std::mutex> lock(mutex_);
  --rif_;
  samples_.push_back({admission_rif, latency_us, now});
  last_completion_ = latency_us;
  expire(now);
}

wire::ProbeResp RifTracker::probe(Clock::time_point now) {
  // Reused per thread so a probe does not allocate; only the copy runs under the lock.
  thread_local std::vector<uint64_t> latencies;
  latencies.clear();
  uint32_t rif;
  {
    std::lock_guard<std::mutex> lock(mutex_);
    expire(now);
    rif = rif_;
    // Idle has no admission bucket of its own: a lone query would be admitted at RIF 1.
    const uint32_t target = std::max(1u, rif_);
    uint32_t distance = std::numeric_limits<uint32_t>::max();
    // Keep only the nearest admission-RIF bucket, pooling both sides on a tie.
    for (const auto& sample : samples_) {
      const uint32_t d = sample.rif > target ? sample.rif - target : target - sample.rif;
      if (d < distance) { distance = d; latencies.clear(); }
      if (d == distance) latencies.push_back(sample.latency);
    }
    if (latencies.empty()) {
      if (!retain_latency_) return {rif_, 0};
      return {rif_, last_estimate_ ? last_estimate_ : last_completion_, true};
    }
  }
  // Median outside the lock in O(n): the same two middle elements a full sort gives.
  const auto n = latencies.size();
  const auto mid = latencies.begin() + n / 2;
  std::nth_element(latencies.begin(), mid, latencies.end());
  const uint64_t high = *mid;
  const uint64_t low = n % 2 ? high : *std::max_element(latencies.begin(), mid);
  const uint64_t estimate = low + (high - low) / 2;
  if (retain_latency_) {
    std::lock_guard<std::mutex> lock(mutex_);
    last_estimate_ = estimate;
  }
  return {rif, estimate};
}
}