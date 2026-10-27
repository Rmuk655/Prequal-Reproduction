#include "capacity.h"

namespace antagonist {
Capacity::Capacity(double allocation, double burst, unsigned workers, bool enabled,
                   uint64_t period_ms, uint64_t seed, uint64_t on_ms, uint64_t off_ms,
                   double multiplier)
    : random_(seed), constrained_(multiplier > 0 ? burst / multiplier : allocation),
      burst_(burst), workers_(workers),
      enabled_(enabled), active_((random_() & 1) != 0),
      on_ms_(on_ms ? on_ms : period_ms), off_ms_(off_ms ? off_ms : period_ms),
      next_(Clock::now() + interval()) {}

Capacity::Clock::duration Capacity::interval() {
  const double mean_ms = active_ ? on_ms_ : off_ms_;
  // Draw a fresh duration each time; active and inactive can have different means.
  const double duration_ms = std::exponential_distribution<double>(1.0 / mean_ms)(random_);
  return std::chrono::duration_cast<Clock::duration>(
      std::chrono::duration<double, std::milli>(duration_ms)) + Clock::duration(1);
}

double Capacity::available(Clock::time_point now) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!enabled_) return burst_;
  // Catch up from the previous deadline, so idle time also advances the schedule.
  while (now >= next_) {
    active_ = !active_;
    next_ += interval();
  }
  return active_ ? constrained_ : burst_;
}
}