// Pure HCL helpers and baseline selection utilities on hand-built inputs.
#include <algorithm>
#include <chrono>
#include <map>
#include <optional>
#include <random>
#include <set>
#include <vector>

#include "candidate_selection.h"
#include "clock.h"
#include "server_state.h"
#include "test_harness.h"

namespace {

  const clock_utils::TimePoint kT0 = clock_utils::now();

  // Probe received `age_ms` after kT0 (larger = newer).
  lb::Probe P(int server, uint32_t rif, double lat, int t_ms = 0) {
    return lb::Probe{server, rif, lat, kT0 + std::chrono::milliseconds(t_ms)};
  }

}

TEST(rif_quantile_nearest_rank) {
  CHECK_EQ(lb::rif_quantile({}, 0.5), 0u);
  std::vector<lb::Probe> ps = {P(0, 5, 1), P(1, 1, 1), P(2, 3, 1), P(3, 2, 1), P(4, 4, 1)};
  CHECK_EQ(lb::rif_quantile(ps, 0.0), 1u);    // max(1, 0) - 1 = 0 -> min
  CHECK_EQ(lb::rif_quantile(ps, 0.2), 1u);    // ceil(1) - 1 = 0
  CHECK_EQ(lb::rif_quantile(ps, 0.21), 2u);   // ceil(1.05) - 1 = 1
  CHECK_EQ(lb::rif_quantile(ps, 0.5), 3u);    // ceil(2.5) - 1 = 2
  CHECK_EQ(lb::rif_quantile(ps, 0.84), 5u);   // ceil(4.2) - 1 = 4
  CHECK_EQ(lb::rif_quantile(ps, 1.0), 5u);
  CHECK_EQ(lb::rif_quantile(ps, -3.0), 1u);   // clamped
  CHECK_EQ(lb::rif_quantile(ps, 7.0), 5u);    // clamped
  CHECK_EQ(lb::rif_quantile({P(0, 9, 1)}, 0.84), 9u);
}

TEST(hcl_inclusive_sensitivity_changes_only_threshold_ties) {
  const std::vector<lb::Probe> ps = {P(0, 1, 900), P(1, 5, 10)};
  CHECK_EQ(*lb::hcl_select(ps, .999, 5), 1u);
  CHECK_EQ(*lb::hcl_select(ps, .999, 5, true), 0u);
  CHECK_EQ(*lb::hcl_worst(ps, .999, 5), 0u);
  CHECK_EQ(*lb::hcl_worst(ps, .999, 5, true), 1u);
  for (bool inclusive : {false, true}) {
    CHECK_EQ(*lb::hcl_select(ps, 0, 5, inclusive), 0u);
    CHECK_EQ(*lb::hcl_select(ps, 1, 5, inclusive), 1u);
    CHECK(!lb::is_hot(ps[0], 5, .5, inclusive));
    CHECK(lb::is_hot(P(2, 6, 1), 5, .5, inclusive));
  }
}

TEST(hcl_select_empty_and_single) {
  CHECK(!lb::hcl_select({}, 0.84).has_value());
  auto i = lb::hcl_select({P(3, 100, 1e6)}, 0.84);
  REQUIRE(i.has_value());
  CHECK_EQ(*i, 0u);
}

TEST(hcl_missing_startup_latency_uses_rif_until_measurements_exist) {
  auto unknown = P(0, 10, 0);
  unknown.latency_stale = true;
  std::vector<lb::Probe> ps = {unknown, P(1, 1, 500), P(2, 2, 100)};
  CHECK_EQ(*lb::hcl_select(ps, 1), 1u);
  CHECK_EQ(*lb::hcl_worst(ps, 1), 0u);
  ps[0].latency_us = 900;
  CHECK_EQ(*lb::hcl_select(ps, 1), 2u);
  // An unknown hot probe must not disable latency selection among measured cold probes.
  ps[0].latency_us = 0;
  CHECK_EQ(*lb::hcl_select(ps, .5, 2), 2u);
}

TEST(hcl_select_prefers_cold_low_latency) {
  // Sorted RIFs {1,2,3,10}; q=0.75 -> threshold 3; only RIF 10 is hot.
  std::vector<lb::Probe> ps = {P(0, 1, 500), P(1, 2, 100), P(2, 3, 300), P(3, 10, 50)};
  auto i = lb::hcl_select(ps, 0.75);
  REQUIRE(i.has_value());
  CHECK_EQ(*i, 1u);

  // q=0.5 -> threshold 2 -> RIFs 1 and 2 are cold.
  i = lb::hcl_select(ps, 0.5);
  REQUIRE(i.has_value());
  CHECK_EQ(*i, 1u);

  // q=1: nothing is hot -> pure latency.
  i = lb::hcl_select(ps, 1.0);
  REQUIRE(i.has_value());
  CHECK_EQ(*i, 3u);

  // q=0: threshold = min RIF, everything hot -> pure RIF.
  i = lb::hcl_select(ps, 0.0);
  REQUIRE(i.has_value());
  CHECK_EQ(*i, 0u);
}

TEST(hcl_select_default_quantile) {
  // 10 probes, q=0.84 -> rank ceil(8.4)=9 -> 9th smallest RIF.
  // RIFs 0..9 -> threshold 8; hot = {9}.
  std::vector<lb::Probe> ps;
  for (int s = 0; s < 10; ++s) ps.push_back(P(s, static_cast<uint32_t>(s), 1000.0 - s * 50));
  auto i = lb::hcl_select(ps, 0.84);
  REQUIRE(i.has_value());
  CHECK_EQ(ps[*i].rif, 8u);
}

TEST(hcl_strict_historical_threshold_and_limits) {
  std::vector<lb::Probe> ps = {P(0, 1, 900), P(1, 1, 800), P(2, 9, 100)};
  uint32_t th = lb::rif_quantile(ps, 0.84);
  CHECK_EQ(th, 9u);
  CHECK(!lb::is_hot(ps[2], th, 0.84));
  CHECK(!lb::is_hot(ps[0], th, 0.84));
  auto i = lb::hcl_select(ps, 0.84, 1);
  REQUIRE(i.has_value());
  CHECK_EQ(*i, 1u);                   // fastest cold probe, not the fast hot one
  auto w = lb::hcl_worst(ps, 0.84, 1);
  REQUIRE(w.has_value());
  CHECK_EQ(*w, 2u);                   // remove-worst targets the high-RIF probe

  // Without a historical limit the helper uses the supplied responses.
  ps = {P(0, 2, 900), P(1, 5, 100), P(2, 5, 50), P(3, 1, 700)};
  i = lb::hcl_select(ps, 0.999);
  REQUIRE(i.has_value());
  CHECK_EQ(*i, 2u);

  // Q_RIF = 1: infinite limit, nothing hot -> pure latency.
  i = lb::hcl_select(ps, 1.0);
  REQUIRE(i.has_value());
  CHECK_EQ(*i, 2u);
  for (const auto& p : ps) CHECK(!lb::is_hot(p, lb::rif_quantile(ps, 1.0), 1.0));

  // Every probe tied: all cold -> lowest latency.
  ps = {P(0, 3, 300), P(1, 3, 100), P(2, 3, 200)};
  i = lb::hcl_select(ps, 0.84);
  REQUIRE(i.has_value());
  CHECK_EQ(*i, 1u);
}

TEST(derive_seed_streams_differ) {
  using namespace lb::seed_stream;
  CHECK(lb::derive_seed(1, kArrivals) != lb::derive_seed(1, kPolicy));
  CHECK(lb::derive_seed(1, kPolicy) != lb::derive_seed(2, kPolicy));
  CHECK_EQ(lb::derive_seed(7, kCosts), lb::derive_seed(7, kCosts));
  // The raw sequences of two components seeded from one user seed don't coincide.
  std::mt19937_64 a(lb::derive_seed(5, kArrivals)), b(lb::derive_seed(5, kPolicy));
  int same = 0;
  for (int k = 0; k < 100; ++k) same += (a() == b());
  CHECK_EQ(same, 0);
}

TEST(hcl_select_tie_breaks) {
  // Equal latency among cold: lower RIF wins.
  std::vector<lb::Probe> ps = {P(0, 2, 100, 0), P(1, 1, 100, 0), P(2, 2, 100, 0)};
  auto i = lb::hcl_select(ps, 1.0);
  REQUIRE(i.has_value());
  CHECK_EQ(*i, 1u);

  // Equal latency and RIF: newer probe wins.
  ps = {P(0, 1, 100, 5), P(1, 1, 100, 9), P(2, 1, 100, 1)};
  i = lb::hcl_select(ps, 1.0);
  REQUIRE(i.has_value());
  CHECK_EQ(*i, 1u);
}

TEST(hcl_worst_rules) {
  std::vector<lb::Probe> ps = {P(0, 1, 500), P(1, 2, 100), P(2, 3, 300), P(3, 10, 50)};
  // q=0.5: threshold 2, hot = {rif 2, 3, 10} -> highest RIF.
  auto w = lb::hcl_worst(ps, 0.5);
  REQUIRE(w.has_value());
  CHECK_EQ(*w, 3u);
  // q=1: nothing hot -> highest latency.
  w = lb::hcl_worst(ps, 1.0);
  REQUIRE(w.has_value());
  CHECK_EQ(*w, 0u);
  CHECK(!lb::hcl_worst({}, 0.5).has_value());
}

TEST(hcl_worst_tie_breaks) {
  // Hot ties on RIF: higher latency is worse.
  std::vector<lb::Probe> ps = {P(0, 0, 10), P(1, 0, 10), P(2, 9, 100), P(3, 9, 300)};
  auto w = lb::hcl_worst(ps, 0.75);   // threshold = 9 -> hot = {2, 3}
  REQUIRE(w.has_value());
  CHECK_EQ(*w, 3u);

  // No hot, equal latency: higher RIF is worse.
  ps = {P(0, 1, 100), P(1, 4, 100), P(2, 2, 100)};
  w = lb::hcl_worst(ps, 1.0);
  REQUIRE(w.has_value());
  CHECK_EQ(*w, 1u);

  // Everything equal: older is worse.
  ps = {P(0, 1, 100, 5), P(1, 1, 100, 2), P(2, 1, 100, 8)};
  w = lb::hcl_worst(ps, 1.0);
  REQUIRE(w.has_value());
  CHECK_EQ(*w, 1u);
}

TEST(oldest_index_by_received_time) {
  CHECK(!lb::oldest_index({}).has_value());
  std::vector<lb::Probe> ps = {P(0, 0, 0, 30), P(1, 0, 0, 10), P(2, 0, 0, 20)};
  auto o = lb::oldest_index(ps);
  REQUIRE(o.has_value());
  CHECK_EQ(*o, 1u);
}

TEST(sample_without_replacement_properties) {
  std::mt19937_64 rng(42);
  for (size_t k = 0; k <= 12; ++k) {
    std::vector<size_t> s = lb::sample_without_replacement(10, k, rng);
    CHECK_EQ(s.size(), std::min<size_t>(k, 10));
    std::set<size_t> uniq(s.begin(), s.end());
    CHECK_EQ(uniq.size(), s.size());
    for (size_t v : s) CHECK(v < 10);
  }
  CHECK(lb::sample_without_replacement(0, 3, rng).empty());

  // Same seed, same draws.
  std::mt19937_64 a(7), b(7);
  for (int i = 0; i < 20; ++i) {
    CHECK(lb::sample_without_replacement(50, 5, a) == lb::sample_without_replacement(50, 5, b));
  }
}

TEST(sample_without_replacement_uniform) {
  std::mt19937_64 rng(1);
  std::vector<int> counts(5, 0);
  const int trials = 20000;
  for (int i = 0; i < trials; ++i) {
    for (size_t v : lb::sample_without_replacement(5, 2, rng)) ++counts[v];
  }
  // Each value appears with probability 2/5 per trial -> 8000 expected.
  for (int c : counts) CHECK(c > 7400 && c < 8600);
}

TEST(healthy_indices_filters_and_fails_open) {
  lb::ServerState st(4);
  auto now = clock_utils::now();
  CHECK(lb::healthy_indices(st, now) == (std::vector<int>{0, 1, 2, 3}));

  st.mark_unhealthy(1, now);
  st.mark_unhealthy(3, now);
  CHECK(lb::healthy_indices(st, now) == (std::vector<int>{0, 2}));

  st.mark_unhealthy(0, now);
  st.mark_unhealthy(2, now);
  CHECK(lb::healthy_indices(st, now) == (std::vector<int>{0, 1, 2, 3}));   // fail open
  CHECK(lb::healthy_indices(st, now, false).empty());

  // After the cooldown (default 1 s) they come back on their own.
  auto later = now + std::chrono::seconds(2);
  CHECK(lb::healthy_indices(st, later, false) == (std::vector<int>{0, 1, 2, 3}));

  lb::ServerState none(0);
  CHECK(lb::healthy_indices(none, now).empty());
}

TEST(pick_uniform_behaviour) {
  std::mt19937_64 rng(3);
  CHECK_EQ(lb::pick_uniform({}, rng), -1);
  CHECK_EQ(lb::pick_uniform({7}, rng), 7);
  std::map<int, int> counts;
  for (int i = 0; i < 9000; ++i) ++counts[lb::pick_uniform({2, 4, 6}, rng)];
  CHECK_EQ(counts.size(), 3u);
  for (auto& kv : counts) {
    CHECK(kv.first == 2 || kv.first == 4 || kv.first == 6);
    CHECK(kv.second > 2600 && kv.second < 3400);
  }
}
