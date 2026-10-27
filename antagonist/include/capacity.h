#pragma once
#include <chrono>
#include <cstdint>
#include <mutex>
#include <random>

namespace antagonist {

// Embedded capacity schedule; it never creates competing busy-loop threads.
// Active means less CPU is available; inactive allows burst capacity.
class Capacity {
 public:
  using Clock = std::chrono::steady_clock;
  // ON/OFF values are mean episode lengths, not fixed timers; zero uses period_ms.
  Capacity(double allocation, double burst, unsigned workers, bool enabled,
           uint64_t period_ms, uint64_t seed, uint64_t on_ms = 0, uint64_t off_ms = 0,
           double multiplier = 0);
  double available(Clock::time_point now = Clock::now());
  // Rates are physical CPU-seconds per wall second, divided equally among workers.
  double per_worker() { return available() / workers_; }

 private:
  Clock::duration interval();
  std::mutex mutex_;
  std::mt19937_64 random_;
  // Zero multiplier preserves the allocation floor. An explicit multiplier
  // uses burst/multiplier instead, for the older Figure 7 calibrated model.
  double constrained_, burst_;
  unsigned workers_;
  bool enabled_, active_;
  uint64_t on_ms_, off_ms_;
  Clock::time_point next_;
};
}
