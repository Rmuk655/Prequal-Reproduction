#pragma once
#include <chrono>
#include <cstdint>
#include <deque>
#include <mutex>
#include "wire.h"

namespace backend {
class RifTracker {
 public:
  using Clock = std::chrono::steady_clock;
  explicit RifTracker(std::chrono::milliseconds history = std::chrono::milliseconds(100))
      : history_(history) {}
  uint32_t admit();
  void complete(uint32_t admission_rif, uint64_t latency_us,
                Clock::time_point now = Clock::now());
  wire::ProbeResp probe(Clock::time_point now = Clock::now());

 private:
  struct Sample { uint32_t rif; uint64_t latency; Clock::time_point time; };
  void expire(Clock::time_point now);
  std::mutex mutex_;
  uint32_t rif_ = 0;
  Clock::duration history_;
  std::deque<Sample> samples_;
};
}