#include "capacity.h"

#include <algorithm>
#include <cmath>
#include <filesystem>
#include <fstream>
#include <stdexcept>
#include <utility>

namespace antagonist {
Capacity::Capacity(double allocation, double burst, unsigned workers, bool enabled,
                   uint64_t period_ms, uint64_t seed, uint64_t on_ms, uint64_t off_ms,
                   double multiplier, std::string pattern, Clock::time_point start,
                   std::string start_file)
    : random_(seed), constrained_(multiplier > 0 ? burst / multiplier : allocation),
      burst_(burst), workers_(workers),
      enabled_(enabled),
      on_ms_(on_ms ? on_ms : period_ms), off_ms_(off_ms ? off_ms : period_ms),
      seed_(seed), pattern_(pattern), start_file_(std::move(start_file)) {
  if (pattern_ != "exponential" && pattern_ != "periodic" && pattern_ != "taper" &&
      pattern_ != "ramp" && pattern_ != "poisson")
    throw std::runtime_error("unknown antagonist pattern: " + pattern_);
  if (!on_ms_ || !off_ms_) throw std::runtime_error("antagonist durations must be positive");
  initialize_schedule(start);
}

void Capacity::initialize_schedule(Clock::time_point start) {
  random_.seed(seed_);
  active_ = (random_() & 1) != 0;
  started_ = start;
  busy_until_ = {};
  phase_ms_ = 0;
  next_ = started_ + interval();
  if (pattern_ != "exponential") {
    random_.seed(seed_);
    if (pattern_ == "poisson") {
      // Include the preceding burst-length window, so the first observation
      // is stationary rather than forcing every backend to start healthy.
      next_ = started_ - std::chrono::milliseconds(on_ms_) + interval();
    } else {
      phase_ms_ = std::uniform_real_distribution<double>(0, on_ms_ + off_ms_)(random_);
    }
  }
}

Capacity::Clock::duration Capacity::interval() {
  const double mean_ms = pattern_ == "poisson" ? off_ms_ : (active_ ? on_ms_ : off_ms_);
  // Draw a fresh duration each time; active and inactive can have different means.
  const double duration_ms = std::exponential_distribution<double>(1.0 / mean_ms)(random_);
  return std::chrono::duration_cast<Clock::duration>(
      std::chrono::duration<double, std::milli>(duration_ms)) + Clock::duration(1);
}

double Capacity::available(Clock::time_point now, bool require_epoch) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!enabled_) return burst_;
  if (!start_file_.empty()) {
    if (!std::filesystem::exists(start_file_)) {
      if (require_epoch)
        throw std::runtime_error("work arrived before antagonist epoch publication: " + start_file_);
      return burst_;
    }
    std::ifstream input(start_file_);
    uint64_t epoch_us = 0;
    std::string trailing;
    const auto maximum = std::chrono::duration_cast<std::chrono::microseconds>(
        Clock::duration::max()).count();
    if (!(input >> epoch_us) || (input >> trailing) || !epoch_us ||
        epoch_us > static_cast<uint64_t>(maximum))
      throw std::runtime_error("invalid antagonist start epoch: " + start_file_);
    initialize_schedule(Clock::time_point(std::chrono::duration_cast<Clock::duration>(
        std::chrono::microseconds(epoch_us))));
    start_file_.clear();
  }
  if (now < started_) {
    if (require_epoch)
      throw std::runtime_error("work arrived before the configured antagonist start");
    return burst_;
  }
  if (pattern_ == "poisson") {
    while (now >= next_) {
      // Overlaps extend the constrained episode, never reduce capacity below
      // the configured floor. Event times do not depend on query traffic.
      busy_until_ = next_ + std::chrono::milliseconds(on_ms_);
      next_ += interval();
    }
    return now < busy_until_ ? constrained_ : burst_;
  }
  if (pattern_ != "exponential") {
    const double elapsed = std::chrono::duration<double, std::milli>(now - started_).count();
    const double position = std::fmod(std::max(0.0, elapsed) + phase_ms_, on_ms_ + off_ms_);
    double interference = position < on_ms_ ? 1 : 0;
    if (position < on_ms_ && pattern_ == "taper")
      interference = 1 - position / on_ms_;
    if (position < on_ms_ && pattern_ == "ramp")
      interference = 1 - std::abs(2 * position / on_ms_ - 1);
    return burst_ - (burst_ - constrained_) * interference;
  }
  // Catch up from the previous deadline, so idle time also advances the schedule.
  while (now >= next_) {
    active_ = !active_;
    next_ += interval();
  }
  return active_ ? constrained_ : burst_;
}
}