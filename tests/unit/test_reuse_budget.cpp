// Prequal reuse budget (paper eq. 1):
//   b_reuse = max(1, (1 + delta) / ((1 - m/n) * r_probe - r_remove))
// and how ProbePool enforces it (integer, unlimited and fractional budgets).
#include <chrono>
#include <cmath>
#include <limits>

#include "clock.h"
#include "probe_pool.h"
#include "test_harness.h"

namespace {

  lb::PoolParams params(size_t m, size_t n, double r_probe, double r_remove, double delta) {
    lb::PoolParams p;
    p.max_size = m;
    p.num_servers = n;
    p.r_probe = r_probe;
    p.r_remove = r_remove;
    p.delta = delta;
    p.min_select_size = 1;   // budgets are checked on single-probe pools
    return p;
  }

  // Adds one fresh probe and selects until the pool drops it; returns the
  // number of successful selections (capped so an unlimited budget terminates).
  int uses_until_removed(lb::ProbePool& pool, int cap = 1000) {
    auto now = clock_utils::now();
    pool.clear();
    pool.add(lb::Probe{0, 0, 100.0, now});
    int uses = 0;
    while (uses < cap && pool.select(now).has_value()) ++uses;
    return uses;
  }

}

TEST(formula_exact_values) {
  // m=10, n=20: (0.5 * 3 - 1) = 0.5 -> (1 + 1) / 0.5 = 4.
  CHECK_NEAR(lb::compute_b_reuse(params(10, 20, 3, 1, 1)), 4.0, 1e-12);
  // Paper defaults with n=100: 2 / (0.84 * 3 - 1) = 2 / 1.52.
  CHECK_NEAR(lb::compute_b_reuse(params(16, 100, 3, 1, 1)), 2.0 / 1.52, 1e-9);
  // delta scales the numerator.
  CHECK_NEAR(lb::compute_b_reuse(params(10, 20, 3, 1, 3)), 8.0, 1e-12);
  // No removals: 2 / (0.5 * 2) = 2.
  CHECK_NEAR(lb::compute_b_reuse(params(10, 20, 2, 0, 1)), 2.0, 1e-12);
}

TEST(formula_clamps_to_one) {
  // 2 / (0.984 * 10) ~ 0.2 -> clamped to 1.
  CHECK_NEAR(lb::compute_b_reuse(params(16, 1000, 10, 0, 1)), 1.0, 1e-12);
  // Exactly 1: 2 / (0.5 * 4 - 0) = 1.
  CHECK_NEAR(lb::compute_b_reuse(params(10, 20, 4, 0, 1)), 1.0, 1e-12);
}

TEST(formula_unlimited_when_denominator_non_positive) {
  CHECK(std::isinf(lb::compute_b_reuse(params(16, 16, 3, 1, 1))));   // m == n
  CHECK(std::isinf(lb::compute_b_reuse(params(16, 4, 3, 1, 1))));    // m > n
  CHECK(std::isinf(lb::compute_b_reuse(params(16, 0, 3, 1, 1))));    // n unknown
  // (1 - 10/20) * 2 - 1 = 0 exactly.
  CHECK(std::isinf(lb::compute_b_reuse(params(10, 20, 2, 1, 1))));
  // Removal faster than effective probing.
  CHECK(std::isinf(lb::compute_b_reuse(params(10, 20, 3, 2, 1))));
  CHECK(lb::compute_b_reuse(params(10, 20, 3, 1, 1)) > 0);
}

TEST(pool_reports_its_budget) {
  lb::ProbePool a(params(10, 20, 3, 1, 1));
  CHECK_NEAR(a.b_reuse(), 4.0, 1e-12);
  lb::ProbePool b(params(16, 8, 3, 1, 1));
  CHECK(std::isinf(b.b_reuse()));
}

TEST(integer_budget_enforced) {
  lb::ProbePool pool(params(10, 20, 3, 1, 1));   // b_reuse = 4
  for (int trial = 0; trial < 20; ++trial) CHECK_EQ(uses_until_removed(pool), 4);
  CHECK_EQ(pool.size(), 0u);
}

TEST(budget_of_one_is_single_use) {
  lb::ProbePool pool(params(10, 20, 4, 0, 1));   // b_reuse = 1
  auto now = clock_utils::now();
  pool.add(lb::Probe{3, 0, 100.0, now});
  pool.add(lb::Probe{5, 0, 200.0, now});
  auto a = pool.select(now);
  REQUIRE(a.has_value());
  CHECK_EQ(*a, 3);                 // lower latency first, then it's gone
  CHECK_EQ(pool.size(), 1u);
  auto b = pool.select(now);
  REQUIRE(b.has_value());
  CHECK_EQ(*b, 5);
  CHECK_EQ(pool.size(), 0u);
  CHECK(!pool.select(now).has_value());
}

TEST(unlimited_budget_never_removes_on_reuse) {
  lb::ProbePool pool(params(16, 4, 3, 1, 1));
  CHECK_EQ(uses_until_removed(pool, 500), 500);
  REQUIRE(pool.size() == 1u);
  CHECK_EQ(pool.snapshot()[0].uses, 500);
  CHECK_EQ(pool.snapshot()[0].rif, 500u);
}

TEST(fractional_budget_random_rounding) {
  // (1 - 10/20) * 4 - 2/3 = 4/3 -> b_reuse = 2 / (4/3) = 1.5.
  lb::PoolParams p = params(10, 20, 4, 2.0 / 3.0, 1);
  CHECK_NEAR(lb::compute_b_reuse(p), 1.5, 1e-9);
  lb::ProbePool pool(p, 12345);
  const int trials = 4000;
  int total = 0, ones = 0, twos = 0;
  for (int i = 0; i < trials; ++i) {
    int u = uses_until_removed(pool);
    CHECK(u == 1 || u == 2);
    total += u;
    if (u == 1) ++ones;
    if (u == 2) ++twos;
  }
  // Expectation is preserved: mean 1.5, roughly half of each.
  double mean = static_cast<double>(total) / trials;
  CHECK_NEAR(mean, 1.5, 0.05);
  CHECK(ones > 0);
  CHECK(twos > 0);
}

TEST(fractional_budget_deterministic_for_seed) {
  lb::PoolParams p = params(16, 100, 3, 1, 1);   // b_reuse ~ 1.316
  lb::ProbePool a(p, 77), b(p, 77);
  for (int i = 0; i < 200; ++i) CHECK_EQ(uses_until_removed(a), uses_until_removed(b));
}
