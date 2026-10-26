#include "cost_distribution.h"

#include <algorithm>
#include <cmath>

namespace wg {

  namespace {

    // Largest double that still converts to uint64_t without overflow.
    constexpr double kMaxCost = 1.8e19;

    // std::normal_distribution needs sd > 0; a degenerate sd never draws from it.
    double safe_sd(double sd) { return (std::isfinite(sd) && sd > 0.0) ? sd : 1.0; }

  }  // namespace

  CostDistribution::CostDistribution(double mean, double sd, uint64_t min, uint64_t seed)
      : mean_(mean), sd_(sd), min_(min), rng_(seed), dist_(mean, safe_sd(sd)) {}

  uint64_t CostDistribution::sample() {
    const double lo = static_cast<double>(min_);
    if (!(std::isfinite(sd_) && sd_ > 0.0)) {
      double v = std::isfinite(mean_) ? std::max(mean_, lo) : lo;
      return static_cast<uint64_t>(std::llround(std::min(v, kMaxCost)));
    }

    // Rejection keeps the exact truncated-normal shape; a draw >= min (an
    // integer) still rounds to >= min.
    for (int i = 0; i < kMaxAttempts; ++i) {
      double x = dist_(rng_);
      if (x >= lo) return static_cast<uint64_t>(std::round(std::min(x, kMaxCost)));
    }
    return min_;   // mean far below min: clamp rather than loop forever
  }

}
