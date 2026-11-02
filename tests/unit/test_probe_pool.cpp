// ProbePool rules: capacity eviction, expiry, HCL selection with RIF++ on
// reuse, reuse-budget removal, and per-query removal (oldest / worst).
#include <algorithm>
#include <atomic>
#include <chrono>
#include <limits>
#include <optional>
#include <thread>
#include <vector>

#include "clock.h"
#include "probe_pool.h"
#include "test_harness.h"

namespace {

  const clock_utils::TimePoint kT0 = clock_utils::now();

  clock_utils::TimePoint at(int ms) { return kT0 + std::chrono::milliseconds(ms); }

  lb::Probe P(int server, uint32_t rif, double lat, int t_ms) {
    return lb::Probe{server, rif, lat, at(t_ms)};
  }

  // Few servers -> b_reuse is unlimited, so reuse never removes a probe and
  // tests can isolate the other rules. min_select_size = 1 so single-probe
  // pools can select (the default of 2 has its own test).
  lb::PoolParams unlimited_params(size_t max_size = 16) {
    lb::PoolParams p;
    p.max_size = max_size;
    p.num_servers = 4;
    p.min_select_size = 1;
    return p;
  }

  bool has_server(const std::vector<lb::Probe>& ps, int server) {
    return std::any_of(ps.begin(), ps.end(), [&](const lb::Probe& p) { return p.server == server; });
  }

}

TEST(add_and_size_snapshot_clear) {
  lb::ProbePool pool(unlimited_params());
  CHECK_EQ(pool.size(), 0u);
  pool.add(P(0, 1, 100, 0));
  pool.add(P(1, 2, 200, 1));
  pool.add(P(2, 3, 300, 2));
  CHECK_EQ(pool.size(), 3u);
  std::vector<lb::Probe> snap = pool.snapshot();
  REQUIRE(snap.size() == 3u);
  CHECK_EQ(snap[0].server, 0);   // insertion order
  CHECK_EQ(snap[1].server, 1);
  CHECK_EQ(snap[2].server, 2);
  CHECK_EQ(snap[1].rif, 2u);
  CHECK_NEAR(snap[2].latency_us, 300, 0);
  pool.clear();
  CHECK_EQ(pool.size(), 0u);
  CHECK(pool.snapshot().empty());
}

TEST(selection_reports_retained_latency_age_and_startup_fallback) {
  auto params = unlimited_params();
  params.q_rif = 1;
  lb::ProbePool pool(params);
  auto unknown = P(0, 10, 0, 0);
  unknown.latency_stale = true;
  pool.add(unknown);
  auto measured = P(1, 1, 300, 0);
  measured.latency_stale = true;
  pool.add(measured);
  lb::PoolSelection info;
  CHECK_EQ(*pool.select(at(10), {}, true, &info), 1);
  CHECK_EQ(info.selected_latency_us, 300);
  CHECK(info.selected_latency_stale);
  CHECK(info.latency_rif_fallback);
  CHECK_EQ(info.selected_probe_age_us, 10000);
  pool.set_scoring([](const lb::Probe& p) { return p.latency_us; });
  CHECK_EQ(*pool.select(at(10), {}, true, &info), 1);
  CHECK(info.latency_rif_fallback);
}

TEST(selection_reports_prior_uses_budget_and_only_expiry_removals) {
  auto params = unlimited_params();
  params.max_age = std::chrono::milliseconds(100);
  lb::ProbePool pool(params);
  pool.add(P(0, 0, 10, 0));
  lb::PoolSelection info;
  CHECK_EQ(*pool.select(at(1), {}, true, &info), 0);
  CHECK_EQ(info.selected_probe_uses, 0);
  CHECK(info.selected_probe_budget > 1);
  CHECK_EQ(info.expired_total, 0u);
  pool.on_send(0, at(1));
  CHECK_EQ(*pool.select(at(2), {}, true, &info), 0);
  CHECK_EQ(info.selected_probe_uses, 1);
  CHECK_EQ(info.expired_total, 0u);
  CHECK(!pool.select(at(101), {}, true, &info));
  CHECK_EQ(info.selected_probe_uses, -1);
  CHECK_EQ(info.expired_total, 1u);
  pool.add(P(1, 0, 20, 102));
  pool.remove_per_query(at(102));
  pool.select(at(103), {}, true, &info);
  CHECK_EQ(info.expired_total, 1u);
}

TEST(selection_observes_raw_history_threshold_without_changing_reuse) {
  auto params = unlimited_params();
  params.q_rif = .5;
  lb::ProbePool observed(params, 5), plain(params, 5);
  for (auto* pool : {&observed, &plain}) {
    pool->add(P(0, 1, 100, 0));
    pool->add(P(1, 5, 10, 0));
  }
  lb::PoolSelection info;
  for (int i = 0; i < 3; ++i) {
    CHECK_EQ(*observed.select(at(0), {}, false, &info), *plain.select(at(0)));
    CHECK_EQ(info.rif_limit, 1);
    CHECK_EQ(info.occupancy, 2u);
    CHECK(!info.fallback);
    CHECK(!info.infinite_limit);
  }
  CHECK_EQ(observed.snapshot()[0].rif, plain.snapshot()[0].rif);
  params.q_rif = 1;
  lb::ProbePool infinite(params);
  infinite.add(P(0, 1, 1, 0));
  infinite.select(at(0), {}, true, &info);
  CHECK(info.infinite_limit);
  CHECK_EQ(info.rif_limit, -1);
  CHECK(!info.selected_hot);
  infinite.clear();
  CHECK(!infinite.select(at(0), {}, true, &info));
  CHECK(info.fallback);
}

TEST(inclusive_pool_marks_maximum_ties_hot_without_changing_the_default) {
  for (bool inclusive : {false, true}) {
    auto params = unlimited_params();
    params.q_rif = .999;
    params.hcl_inclusive = inclusive;
    lb::ProbePool pool(params);
    pool.add(P(0, 1, 900, 0));
    pool.add(P(1, 5, 10, 0));
    lb::PoolSelection info;
    CHECK_EQ(*pool.select(at(0), {}, true, &info), inclusive ? 0 : 1);
    CHECK_EQ(info.rif_limit, 5);
  }
}

TEST(scored_pool_consumes_best_current_duplicate_and_bumps_all_server_entries) {
  auto params = unlimited_params();
  params.q_rif = 0;
  params.min_select_size = 2;
  lb::ProbePool pool(params);
  pool.set_scoring([](const lb::Probe& p) { return .5 * (p.latency_us + 100 * p.rif); });
  pool.add(P(0, 0, 300, 0));
  pool.add(P(0, 2, 10, 0));
  for (int i = 0; i < 10; ++i) CHECK_EQ(*pool.select(at(0), {}, true), 0);
  CHECK_EQ(pool.snapshot()[1].uses, 0);
  pool.on_send(0, at(0));
  auto probes = pool.snapshot();
  CHECK_EQ(probes[0].uses, 0);
  CHECK_EQ(probes[1].uses, 1); // HCL would have consumed the first entry
  CHECK_EQ(probes[0].rif, 1u);
  CHECK_EQ(probes[1].rif, 3u);
  // A fallback still updates cached RIF, even below min_select_size.
  pool.clear();
  pool.add(P(1, 0, 1, 0));
  CHECK(!pool.select(at(0), {}, true));
  pool.on_send(1, at(0));
  CHECK_EQ(pool.snapshot()[0].rif, 1u);
}

TEST(scored_pool_preserves_health_expiry_reuse_and_worst_removal) {
  auto params = unlimited_params();
  params.max_size = 3;
  params.num_servers = 30;
  params.r_probe = 3;
  params.r_remove = 1;
  params.delta = 0; // reuse budget=1
  lb::ProbePool pool(params);
  pool.set_scoring([](const lb::Probe& p) { return p.latency_us; });
  pool.add(P(0, 0, 10, 0));
  pool.add(P(1, 0, 20, 1));
  pool.add(P(2, 0, 30, 2));
  CHECK_EQ(*pool.select(at(2), [](int s) { return s != 0; }, true), 1);
  pool.on_send(1, at(2));
  CHECK(!has_server(pool.snapshot(), 1));
  CHECK(has_server(pool.snapshot(), 0)); // ineligible probe was not consumed
  pool.add(P(1, 0, 100, 3));
  CHECK_EQ(pool.remove_per_query(at(3)), 1u); // oldest: server 0
  CHECK_EQ(pool.remove_per_query(at(3)), 1u); // worst score: server 1
  CHECK(!has_server(pool.snapshot(), 1));
  CHECK_EQ(pool.size(), 1u);
  CHECK(!pool.select(at(1003), {}, true)); // same expiry as HCL
  CHECK_EQ(pool.size(), 0u);
}

TEST(add_resets_uses) {
  lb::ProbePool pool(unlimited_params());
  lb::Probe p = P(0, 1, 100, 0);
  p.uses = 5;
  pool.add(p);
  REQUIRE(pool.size() == 1u);
  CHECK_EQ(pool.snapshot()[0].uses, 0);
}

TEST(full_pool_evicts_oldest_by_received) {
  lb::ProbePool pool(unlimited_params(3));
  // Inserted out of time order: oldest is server 1 (t=1), not the first added.
  pool.add(P(0, 0, 100, 3));
  pool.add(P(1, 0, 100, 1));
  pool.add(P(2, 0, 100, 2));
  pool.add(P(3, 0, 100, 4));
  CHECK_EQ(pool.size(), 3u);
  std::vector<lb::Probe> snap = pool.snapshot();
  CHECK(!has_server(snap, 1));
  CHECK(has_server(snap, 0));
  CHECK(has_server(snap, 2));
  CHECK(has_server(snap, 3));

  pool.add(P(4, 0, 100, 5));
  snap = pool.snapshot();
  CHECK_EQ(snap.size(), 3u);
  CHECK(!has_server(snap, 2));   // t=2 was next-oldest
}

TEST(select_empty_returns_nullopt) {
  lb::ProbePool pool(unlimited_params());
  CHECK(!pool.select(at(0)).has_value());
}

TEST(history_is_independent_of_surviving_pool_and_expires) {
  auto params = unlimited_params(2);
  params.q_rif = 0.5;
  params.max_age = std::chrono::seconds(5);
  lb::ProbePool low(params), high(params);
  for (int i = 0; i < 20; ++i) {
    low.add(P(2, 0, 100, i));
    high.add(P(2, 100, 100, i));
  }
  for (auto* pool : {&low, &high}) {
    pool->add(P(0, 1, 900, 30));
    pool->add(P(1, 9, 100, 31));
  }
  CHECK_EQ(*low.select(at(40), {}, true), 0);
  CHECK_EQ(*high.select(at(40), {}, true), 1);
  CHECK_EQ(*high.select(at(1100), {}, true), 0); // stale history cannot keep high limit
}

TEST(deferred_selection_accounts_only_actual_chosen_server) {
  auto params = unlimited_params();
  params.q_rif = 1;
  lb::ProbePool pool(params);
  pool.add(P(0, 0, 10, 0));
  pool.add(P(1, 0, 50, 1));
  pool.add(P(1, 0, 60, 2));
  for (int i = 0; i < 20; ++i) CHECK_EQ(*pool.select(at(3), {}, true), 0);
  for (const auto& probe : pool.snapshot()) CHECK_EQ(probe.uses, 0);
  // Actual send can be a random fallback, not the candidate returned above.
  pool.on_send(1, at(3));
  int uses = 0;
  for (const auto& probe : pool.snapshot()) {
    CHECK_EQ(probe.rif, probe.server == 1 ? 1u : 0u);
    if (probe.server == 0) CHECK_EQ(probe.uses, 0);
    uses += probe.uses;
  }
  CHECK_EQ(uses, 1);
}

TEST(select_applies_hcl) {
  lb::PoolParams p = unlimited_params();
  p.q_rif = 0.75;
  lb::ProbePool pool(p);
  // Sorted history {1,2,3,10}; threshold 3 -> server 3 is hot; 1 is fastest cold.
  pool.add(P(0, 1, 500, 0));
  pool.add(P(1, 2, 100, 1));
  pool.add(P(2, 3, 300, 2));
  pool.add(P(3, 10, 50, 3));
  auto s = pool.select(at(10));
  REQUIRE(s.has_value());
  CHECK_EQ(*s, 1);
}

TEST(select_increments_rif_and_uses) {
  lb::ProbePool pool(unlimited_params());
  pool.add(P(2, 4, 700, 0));
  for (int i = 1; i <= 5; ++i) {
    auto s = pool.select(at(10));
    REQUIRE(s.has_value());
    CHECK_EQ(*s, 2);
    std::vector<lb::Probe> snap = pool.snapshot();
    REQUIRE(snap.size() == 1u);
    CHECK_EQ(snap[0].uses, i);
    CHECK_EQ(snap[0].rif, static_cast<uint32_t>(4 + i));
    CHECK_NEAR(snap[0].latency_us, 700, 0);   // latency is left unchanged
  }
}

TEST(rif_increment_shifts_selection) {
  // Pure RIF control (q_rif = 0): the bumped RIF on reuse makes the pool
  // spread consecutive picks instead of hammering one server.
  lb::PoolParams p = unlimited_params();
  p.q_rif = 0.0;
  lb::ProbePool pool(p);
  pool.add(P(0, 0, 100, 0));
  pool.add(P(1, 1, 100, 1));
  auto a = pool.select(at(5));   // server 0: rif 0 -> 1
  auto b = pool.select(at(5));   // tie at rif 1, equal latency -> newer probe (server 1)
  REQUIRE(a.has_value());
  REQUIRE(b.has_value());
  CHECK_EQ(*a, 0);
  CHECK_EQ(*b, 1);
}

TEST(min_select_size) {
  CHECK_EQ(lb::PoolParams{}.min_select_size, 2u);   // paper §4: fall back below 2
  lb::PoolParams p = unlimited_params();
  p.min_select_size = 2;
  lb::ProbePool pool(p);
  pool.add(P(0, 0, 100, 0));
  CHECK(!pool.select(at(1)).has_value());
  CHECK_EQ(pool.size(), 1u);   // refusing to select doesn't consume anything
  pool.add(P(1, 0, 50, 1));
  auto s = pool.select(at(2));
  REQUIRE(s.has_value());
  CHECK_EQ(*s, 1);
}

TEST(expiry_by_age) {
  lb::PoolParams p = unlimited_params();
  p.max_age = std::chrono::milliseconds(100);
  lb::ProbePool pool(p);
  pool.add(P(0, 0, 100, 0));
  pool.add(P(1, 0, 100, 50));
  pool.add(P(2, 0, 100, 90));

  CHECK_EQ(pool.expire(at(100)), 0u);    // age == max_age is still fresh
  CHECK_EQ(pool.expire(at(120)), 1u);    // server 0 is 120 ms old
  CHECK_EQ(pool.size(), 2u);
  CHECK(!has_server(pool.snapshot(), 0));

  // select() expires first, so a stale-only pool yields nothing.
  auto s = pool.select(at(1000));
  CHECK(!s.has_value());
  CHECK_EQ(pool.size(), 0u);
}

TEST(select_skips_expired_probe) {
  lb::PoolParams p = unlimited_params();
  p.max_age = std::chrono::milliseconds(100);
  lb::ProbePool pool(p);
  pool.add(P(0, 0, 10, 0));     // best, but will be stale
  pool.add(P(1, 0, 900, 150));
  auto s = pool.select(at(160));
  REQUIRE(s.has_value());
  CHECK_EQ(*s, 1);
}

TEST(remove_per_query_alternates_oldest_then_worst) {
  lb::PoolParams p = unlimited_params();
  p.q_rif = 0.5;
  p.r_remove = 1.0;
  lb::ProbePool pool(p);
  pool.add(P(1, 1, 100, 1));   // oldest
  pool.add(P(2, 9, 5, 2));     // hot
  pool.add(P(3, 1, 50, 3));
  pool.add(P(4, 2, 70, 4));

  // 1st removal: oldest -> server 1.
  CHECK_EQ(pool.remove_per_query(at(10)), 1u);
  std::vector<lb::Probe> snap = pool.snapshot();
  CHECK_EQ(snap.size(), 3u);
  CHECK(!has_server(snap, 1));

  // 2nd removal: HCL-worst. Historical threshold 1 -> highest hot RIF is server 2.
  CHECK_EQ(pool.remove_per_query(at(10)), 1u);
  snap = pool.snapshot();
  CHECK_EQ(snap.size(), 2u);
  CHECK(!has_server(snap, 2));
  CHECK(has_server(snap, 3));
  CHECK(has_server(snap, 4));

  // 3rd: oldest again -> server 3.
  CHECK_EQ(pool.remove_per_query(at(10)), 1u);
  snap = pool.snapshot();
  REQUIRE(snap.size() == 1u);
  CHECK_EQ(snap[0].server, 4);
}

TEST(rif_bump_applies_to_every_probe_of_the_server) {
  // Regression: duplicates for one server (common when m >= n) must all see
  // the client's own query, or the older duplicate attracts the next query.
  lb::PoolParams p = unlimited_params();
  p.q_rif = 0.5;
  lb::ProbePool pool(p);
  pool.add(P(0, 0, 100, 0));   // older probe for server 0
  pool.add(P(0, 0, 100, 5));   // newer probe for server 0 (wins the tie)
  pool.add(P(1, 0, 100, 1));
  auto a = pool.select(at(6));
  REQUIRE(a.has_value());
  CHECK_EQ(*a, 0);
  int used = 0;
  for (const lb::Probe& pr : pool.snapshot()) {
    if (pr.server == 0) CHECK_EQ(pr.rif, 1u);   // both duplicates bumped
    if (pr.server == 1) CHECK_EQ(pr.rif, 0u);
    used += pr.uses;
  }
  CHECK_EQ(used, 1);                            // uses++ only on the chosen probe
  // Server 1 now has the lowest RIF, so it wins rather than the stale duplicate.
  auto b = pool.select(at(6));
  REQUIRE(b.has_value());
  CHECK_EQ(*b, 1);
}

TEST(select_eligibility_filter) {
  lb::PoolParams p = unlimited_params();
  p.q_rif = 1.0;   // pure latency, to make the expected pick obvious
  lb::ProbePool pool(p);
  pool.add(P(0, 0, 10, 0));    // best, but its server is excluded
  pool.add(P(1, 0, 50, 1));
  pool.add(P(2, 0, 90, 2));
  auto not0 = [](int server) { return server != 0; };
  auto s = pool.select(at(5), not0);
  REQUIRE(s.has_value());
  CHECK_EQ(*s, 1);                              // next HCL choice, not random
  for (const lb::Probe& pr : pool.snapshot()) {
    if (pr.server == 0) {
      CHECK_EQ(pr.rif, 0u);                     // skipped probe left untouched
      CHECK_EQ(pr.uses, 0);
    }
    if (pr.server == 1) CHECK_EQ(pr.rif, 1u);   // bump lands on the real target
  }
  // Nothing eligible -> nullopt, nothing consumed.
  CHECK(!pool.select(at(5), [](int) { return false; }).has_value());
  CHECK_EQ(pool.size(), 3u);
  // min_select_size counts eligible probes only.
  lb::PoolParams p2 = unlimited_params();
  p2.min_select_size = 2;
  lb::ProbePool pool2(p2);
  pool2.add(P(0, 0, 10, 0));
  pool2.add(P(1, 0, 50, 1));
  CHECK(!pool2.select(at(5), not0).has_value());
  CHECK(pool2.select(at(5)).has_value());
}

TEST(non_finite_r_remove_is_harmless) {
  lb::PoolParams p = unlimited_params();
  p.r_remove = std::numeric_limits<double>::infinity();
  lb::ProbePool pool(p);
  for (int i = 0; i < 5; ++i) pool.add(P(i % 4, 0, 100, i));
  CHECK_EQ(pool.remove_per_query(at(10)), 5u);   // clamped to the pool, no UB
  pool.add(P(0, 0, 100, 11));
  CHECK_EQ(pool.remove_per_query(at(12)), 1u);   // accumulator still sane
}

TEST(remove_per_query_fractional_rate) {
  lb::PoolParams p = unlimited_params();
  p.r_remove = 0.25;
  lb::ProbePool pool(p);
  for (int i = 0; i < 16; ++i) pool.add(P(i % 4, 0, 100, i));
  size_t removed = 0;
  for (int i = 0; i < 40; ++i) removed += pool.remove_per_query(at(20));
  CHECK_EQ(removed, 10u);
  CHECK_EQ(pool.size(), 6u);
}

TEST(remove_per_query_rate_above_one) {
  lb::PoolParams p = unlimited_params();
  p.r_remove = 2.0;
  lb::ProbePool pool(p);
  for (int i = 0; i < 10; ++i) pool.add(P(i % 4, 0, 100, i));
  CHECK_EQ(pool.remove_per_query(at(20)), 2u);
  CHECK_EQ(pool.size(), 8u);
}

TEST(remove_per_query_zero_rate_and_expiry_not_counted) {
  lb::PoolParams p = unlimited_params();
  p.r_remove = 0.0;
  p.max_age = std::chrono::milliseconds(100);
  lb::ProbePool pool(p);
  pool.add(P(0, 0, 100, 0));
  pool.add(P(1, 0, 100, 200));
  for (int i = 0; i < 10; ++i) CHECK_EQ(pool.remove_per_query(at(250)), 0u);
  // Server 0 expired (not counted), server 1 stays.
  REQUIRE(pool.size() == 1u);
  CHECK_EQ(pool.snapshot()[0].server, 1);
}

TEST(concurrent_add_select_smoke) {
  lb::PoolParams p = unlimited_params(16);
  p.max_age = std::chrono::seconds(10);
  lb::ProbePool pool(p, 5);
  std::atomic<bool> stop{false};
  std::atomic<int> bad{0};
  std::thread adder([&] {
    int i = 0;
    while (!stop.load()) {
      pool.add(lb::Probe{i % 4, static_cast<uint32_t>(i % 7), 100.0 + i % 13, clock_utils::now()});
      ++i;
    }
  });
  std::vector<std::thread> selectors;
  for (int t = 0; t < 4; ++t) {
    selectors.emplace_back([&] {
      for (int i = 0; i < 20000; ++i) {
        auto s = pool.select();
        if (s && (*s < 0 || *s >= 4)) bad.fetch_add(1);
        pool.remove_per_query();
      }
    });
  }
  for (auto& t : selectors) t.join();
  stop.store(true);
  adder.join();
  CHECK_EQ(bad.load(), 0);
  CHECK(pool.size() <= 16u);
}
