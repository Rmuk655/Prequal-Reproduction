// CostDistribution: truncation, moments, determinism, degenerate parameters.
#include <cmath>
#include <cstdint>
#include <vector>

#include "cost_distribution.h"
#include "test_harness.h"

namespace {

  struct Moments {
    double mean = 0, sd = 0;
    uint64_t min = UINT64_MAX;
  };

  Moments sample_moments(wg::CostDistribution& d, int n) {
    std::vector<double> xs;
    xs.reserve(n);
    Moments m;
    for (int i = 0; i < n; ++i) {
      uint64_t v = d.sample();
      if (v < m.min) m.min = v;
      xs.push_back(static_cast<double>(v));
      m.mean += xs.back();
    }
    m.mean /= n;
    for (double x : xs) m.sd += (x - m.mean) * (x - m.mean);
    m.sd = std::sqrt(m.sd / (n - 1));
    return m;
  }

}

TEST(accessors) {
  wg::CostDistribution d(500, 50, 3, 9);
  CHECK_NEAR(d.mean(), 500, 0);
  CHECK_NEAR(d.sd(), 50, 0);
  CHECK_EQ(d.min(), 3u);
}

TEST(moments_when_truncation_negligible) {
  wg::CostDistribution d(5000, 1000, 1, 42);
  Moments m = sample_moments(d, 40000);
  CHECK_NEAR(m.mean, 5000, 50);
  CHECK_NEAR(m.sd, 1000, 40);
  CHECK(m.min >= 1u);
}

TEST(paper_style_sd_equals_mean) {
  // N(1000, 1000) truncated at ~0: mean = mu + sigma * phi(1) / Phi(1)
  //   = 1000 + 1000 * 0.24197 / 0.84134 ~ 1287.6.
  wg::CostDistribution d(1000, 1000, 1, 7);
  Moments m = sample_moments(d, 60000);
  CHECK(m.min >= 1u);
  CHECK_NEAR(m.mean, 1287.6, 30);
}

TEST(never_below_min) {
  wg::CostDistribution d(100, 300, 50, 5);
  for (int i = 0; i < 20000; ++i) CHECK(d.sample() >= 50u);
}

TEST(mean_far_below_min_clamps_and_terminates) {
  wg::CostDistribution d(-1000, 1, 5, 1);
  for (int i = 0; i < 1000; ++i) CHECK_EQ(d.sample(), 5u);
}

TEST(zero_sd_is_constant) {
  wg::CostDistribution d(1234.4, 0, 1, 1);
  for (int i = 0; i < 100; ++i) CHECK_EQ(d.sample(), 1234u);
  wg::CostDistribution e(0.3, 0, 1, 1);
  CHECK_EQ(e.sample(), 1u);
  wg::CostDistribution f(10, -5, 20, 1);   // negative sd treated like 0
  CHECK_EQ(f.sample(), 20u);
}

TEST(deterministic_per_seed) {
  wg::CostDistribution a(1000, 400, 1, 99), b(1000, 400, 1, 99), c(1000, 400, 1, 100);
  bool any_diff = false;
  for (int i = 0; i < 1000; ++i) {
    uint64_t x = a.sample();
    CHECK_EQ(x, b.sample());
    if (x != c.sample()) any_diff = true;
  }
  CHECK(any_diff);
}
