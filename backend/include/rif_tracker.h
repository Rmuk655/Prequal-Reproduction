#pragma once
#include <chrono>
#include <cstdint>
#include <deque>
#include <mutex>
#include "wire.h"

namespace backend {
// Shared by connection readers and workers; the mutex protects counts and samples.
class RifTracker {
 public:
  using Clock = std::chrono::steady_clock;
  explicit RifTracker(std::chrono::milliseconds history = std::chrono::milliseconds(100),
                      bool retain_latency = false)
      : history_(history), retain_latency_(retain_latency) {}
  // Count this query before it waits in the queue; return the count including it.
  uint32_t admit();
  // Call once when work finishes, even if its client has disconnected.
  void complete(uint32_t admission_rif, uint64_t latency_us,
                Clock::time_point now = Clock::now());
  // Estimate latency from recent completions with a similar admission count.
  wire::ProbeResp probe(Clock::time_point now = Clock::now());

 private:
  struct Sample { uint32_t rif; uint64_t latency; Clock::time_point time; };
  void expire(Clock::time_point now);
  std::mutex mutex_;
  uint32_t rif_ = 0;
  Clock::duration history_;
  std::deque<Sample> samples_;
  bool retain_latency_;
  uint64_t last_estimate_ = 0, last_completion_ = 0;
};
}