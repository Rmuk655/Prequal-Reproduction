#pragma once
#include <chrono>
#include <cstdint>
#include <mutex>
#include <random>

namespace antagonist {

// Embedded capacity schedule; it never creates competing busy-loop threads.
class Capacity {
 public:
  using Clock = std::chrono::steady_clock;
  Capacity(double allocation, double burst, unsigned workers, bool enabled,
           uint64_t period_ms, uint64_t seed, uint64_t on_ms = 0, uint64_t off_ms = 0);
  double available(Clock::time_point now = Clock::now());
  double per_worker() { return available() / workers_; }

 private:
  Clock::duration interval();
  std::mutex mutex_;
  std::mt19937_64 random_;
  double allocation_, burst_;
  unsigned workers_;
  bool enabled_, active_;
  uint64_t on_ms_, off_ms_;
  Clock::time_point next_;
};
}
