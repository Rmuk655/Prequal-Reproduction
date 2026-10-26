#pragma once
#include <cstdint>
#include <random>

/*
 * Per-query cost (abstract work units for the backend's hash loop), drawn from
 * a normal distribution truncated to [min, inf). The paper's testbed uses
 * sd == mean, truncated at zero; we truncate at `min` (default 1) so every
 * query does some work.
 *
 * Truncation is by resampling (exact conditional distribution); after a capped
 * number of rejected draws (e.g. a mean far below min) the value is clamped to
 * min so sample() always terminates. sd <= 0 yields round(max(mean, min)).
 *
 * Not thread-safe: use one instance per thread.
 *
 * Usage Example
 *
 * #include "cost_distribution.h"
 *
 * wg::CostDistribution costs(5000, 5000, 1, seed);
 * uint64_t c = costs.sample();
 */

namespace wg {

  class CostDistribution {
   public:
    CostDistribution(double mean, double sd, uint64_t min = 1, uint64_t seed = 1);

    uint64_t sample();

    double mean() const { return mean_; }
    double sd() const { return sd_; }
    uint64_t min() const { return min_; }

    static constexpr int kMaxAttempts = 64;   // resampling cap before clamping

   private:
    double mean_;
    double sd_;
    uint64_t min_;
    std::mt19937_64 rng_;
    std::normal_distribution<double> dist_;
  };

}
