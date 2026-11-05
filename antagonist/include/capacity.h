#pragma once
#include <chrono>
#include <cstdint>
#include <mutex>
#include <random>
#include <string>

namespace antagonist {

// Embedded capacity schedule; it never creates competing busy-loop threads.
// Active means less CPU is available; inactive allows burst capacity.
class Capacity {
 public:
  using Clock = std::chrono::steady_clock;
  // Exponential is the original random ON/OFF model. Other shapes use fixed
  // durations; Poisson uses ON as burst length and OFF as mean arrival gap.
  // Zero ON/OFF uses period_ms. An explicit start permits deterministic tests.
  Capacity(double allocation, double burst, unsigned workers, bool enabled,
           uint64_t period_ms, uint64_t seed, uint64_t on_ms = 0, uint64_t off_ms = 0,
           double multiplier = 0, std::string pattern = "exponential",
           Clock::time_point start = Clock::now(), std::string start_file = {});
  double available(Clock::time_point now = Clock::now(), bool require_epoch = false);
  // Rates are physical CPU-seconds per wall second, divided equally among workers.
  double per_worker() { return available(Clock::now(), true) / workers_; }

 private:
  Clock::duration interval();
  void initialize_schedule(Clock::time_point start);
  std::mutex mutex_;
  std::mt19937_64 random_;
  // Zero multiplier preserves the allocation floor. An explicit multiplier
  // uses burst/multiplier instead, for the older Figure 7 calibrated model.
  double constrained_, burst_;
  unsigned workers_;
  bool enabled_, active_;
  uint64_t on_ms_, off_ms_, seed_;
  std::string pattern_;
  std::string start_file_;
  Clock::time_point started_;
  double phase_ms_ = 0;
  Clock::time_point busy_until_{};
  Clock::time_point next_;
};
}
