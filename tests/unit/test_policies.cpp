// Baseline policies (random, round_robin, wrr, least_loaded, ll_po2c), the
// factory, and the Router facade. No network: prequal is only exercised
// unstarted here (its select() then always uses the random fallback);
// test_prequal.cpp covers it against real fake backends.
#include <algorithm>
#include <atomic>
#include <chrono>
#include <map>
#include <memory>
#include <set>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

#include "clock.h"
#include "candidate_selection.h"
#include "policies.h"
#include "policy.h"
#include "router.h"
#include "server_state.h"
#include "test_harness.h"
#include "transport.h"
#include "support/fake_backend.h"

namespace {

  // Servers with unreachable endpoints; nothing here connects to them.
  std::vector<lb::ServerInfo> make_servers(size_t n, std::vector<double> weights = {}) {
    std::vector<lb::ServerInfo> v;
    for (size_t i = 0; i < n; ++i) {
      lb::ServerInfo s;
      s.id = static_cast<int>(i);
      s.endpoint = {"127.0.0.1", "1"};
      s.weight = i < weights.size() ? weights[i] : 1.0;
      v.push_back(s);
    }
    return v;
  }

  struct Fixture {
    std::vector<lb::ServerInfo> servers;
    lb::ServerState state;
    lb::PolicyDeps deps;

    explicit Fixture(size_t n, std::vector<double> weights = {}, bool wrr_dynamic = true)
        : servers(make_servers(n, std::move(weights))), state(n) {
      deps.servers = &servers;
      deps.state = &state;
      deps.transport = transport::make_tcp();
      deps.seed = 42;
      deps.wrr_dynamic = wrr_dynamic;
    }

    std::vector<int> counts(lb::Policy& p, int picks) {
      std::vector<int> c(servers.size(), 0);
      for (int i = 0; i < picks; ++i) {
        int s = p.select();
        if (s < 0 || s >= static_cast<int>(servers.size())) return {};
        ++c[s];
      }
      return c;
    }

    // Record a completed query so client-local stats (latency, successes) exist.
    void complete(int server, double latency_us, bool ok, int times = 1) {
      for (int i = 0; i < times; ++i) {
        state.on_send(server);
        state.on_complete(server, latency_us, ok);
      }
    }
  };

  const std::vector<std::string> kBaselines = {"random", "round_robin", "wrr", "least_loaded",
                                               "ll_po2c"};

}

// ---------------------------------------------------------------- factory

TEST(ll_selection_diagnostics_preserve_choices_and_observe_actual_candidates) {
  for (const std::string name : {"least_loaded", "least_loaded_cyclic", "least_loaded_random", "ll_po2c"}) {
    Fixture fx(10);
    auto plain = lb::make_policy(name, fx.deps);
    auto observed = lb::make_policy(name, fx.deps);
    int previous = -1;
    for (int i = 0; i < 100; ++i) {
      lb::SelectionInfo info;
      const int chosen = observed->select_observed(&info);
      CHECK_EQ(chosen, plain->select());
      REQUIRE(!info.counts.empty());
      CHECK_EQ(info.local_rif, *std::min_element(info.counts.begin(), info.counts.end()));
      CHECK_EQ(info.minimum_ties, std::count(info.counts.begin(), info.counts.end(), info.local_rif));
      CHECK_EQ(info.candidates.size(), name == "ll_po2c" ? 2u : 10u);
      if (name == "least_loaded") CHECK_EQ(info.previous_server, previous);
      else if (name == "ll_po2c") CHECK(info.candidates[0] != info.candidates[1]);
      previous = chosen;
      fx.state.on_send(chosen);
    }
  }
}

TEST(factory_builds_every_policy) {
  std::vector<std::string> names = lb::policy_names();
  std::vector<std::string> expected = {"random", "round_robin", "wrr", "least_loaded",
                                     "ll_po2c", "prequal", "yarp_po2c", "linear", "c3",
                                     "least_loaded_cyclic", "least_loaded_random"};
  for (int d = 1; d <= 10; ++d)
    if (d != 2) expected.push_back("ll_po" + std::to_string(d) + "c");
  for (int d : {1, 3, 5, 10}) expected.push_back("yarp_po" + std::to_string(d) + "c");
  CHECK(names == expected);
  Fixture fx(3);
  for (const std::string& n : names) {
    auto p = lb::make_policy(n, fx.deps);
    REQUIRE(p != nullptr);
    CHECK_EQ(p->name(), n);
    int s = p->select();
    CHECK(s >= 0 && s < 3);
    lb::ProbeStats ps = p->probe_stats();
    CHECK_EQ(ps.sent, 0u);
  }
}

TEST(power_of_d_observes_distinct_healthy_candidates_and_selects_their_minimum) {
  Fixture fx(10);
  for (int server = 0; server < 10; ++server)
    for (int i = 0; i < server; ++i) fx.state.on_send(server);
  fx.state.mark_unhealthy(3);
  for (int d = 1; d <= 10; ++d) {
    auto policy = lb::make_policy("ll_po" + std::to_string(d) + "c", fx.deps);
    for (int i = 0; i < 100; ++i) {
      lb::SelectionInfo info;
      const int chosen = policy->select_observed(&info);
      CHECK_EQ(info.candidates.size(), static_cast<size_t>(std::min(d, 9)));
      CHECK_EQ(std::set<int>(info.candidates.begin(), info.candidates.end()).size(),
               info.candidates.size());
      CHECK(std::find(info.candidates.begin(), info.candidates.end(), 3) == info.candidates.end());
      CHECK(std::find(info.candidates.begin(), info.candidates.end(), chosen) != info.candidates.end());
      CHECK_EQ(fx.state.rif(chosen), *std::min_element(info.counts.begin(), info.counts.end()));
      CHECK_EQ(info.minimum_ties, std::count(info.counts.begin(), info.counts.end(), info.local_rif));
      if (d >= 9) CHECK_EQ(chosen, 0);
    }
  }
  CHECK_THROWS(lb::LlPo2cPolicy(fx.deps, 0));
}

TEST(power_of_one_is_uniform_and_power_of_all_randomizes_only_global_minimum_ties) {
  Fixture fx(4);
  for (int i = 0; i < 3; ++i) fx.state.on_send(1);
  for (int i = 0; i < 2; ++i) fx.state.on_send(3);
  auto one = lb::make_policy("ll_po1c", fx.deps);
  auto all = lb::make_policy("ll_po4c", fx.deps);
  const auto random_counts = fx.counts(*one, 12000);
  for (int n : random_counts) CHECK(n > 2700 && n < 3300);
  const auto minimum_counts = fx.counts(*all, 12000);
  CHECK_EQ(minimum_counts[1], 0);
  CHECK_EQ(minimum_counts[3], 0);
  CHECK(minimum_counts[0] > 5700 && minimum_counts[0] < 6300);
  CHECK(minimum_counts[2] > 5700 && minimum_counts[2] < 6300);
}

TEST(power_of_two_preserves_historical_candidate_and_tie_rng_stream) {
  Fixture fx(10);
  auto policy = lb::make_policy("ll_po2c", fx.deps);
  std::mt19937_64 reference(lb::derive_seed(fx.deps.seed, lb::seed_stream::kPolicy));
  for (int i = 0; i < 500; ++i) {
    fx.state.on_send(i % 10);
    if (i % 3 == 0) fx.state.on_complete(i % 10, 0, true);
    const auto pick = lb::sample_without_replacement(10, 2, reference);
    const bool coin = (reference() & 1) != 0;
    const int a = static_cast<int>(pick[0]), b = static_cast<int>(pick[1]);
    const auto ra = fx.state.rif(a), rb = fx.state.rif(b);
    const int expected = ra < rb ? a : rb < ra ? b : coin ? a : b;
    lb::SelectionInfo info;
    CHECK_EQ(policy->select_observed(&info), expected);
    CHECK(info.candidates == (std::vector<int>{a, b}));
    CHECK(info.counts == (std::vector<int64_t>{ra, rb}));
  }
}

TEST(forward_cyclic_ties_visit_every_server_and_have_seeded_initial_offsets) {
  std::set<int> initial;
  for (uint64_t seed = 0; seed < 30; ++seed) {
    Fixture fx(10);
    fx.deps.seed = seed;
    auto policy = lb::make_policy("least_loaded_cyclic", fx.deps);
    lb::SelectionInfo info;
    const int first = policy->select_observed(&info);
    initial.insert(first);
    CHECK_EQ(first, (info.previous_server + 1) % 10);
    for (int i = 1; i < 30; ++i) CHECK_EQ(policy->select(), (first + i) % 10);
  }
  CHECK(initial.size() > 5);
}

TEST(random_ties_sample_all_minima_without_choosing_more_loaded_servers) {
  Fixture fx(5);
  fx.state.on_send(1);
  fx.state.on_send(3);
  auto policy = lb::make_policy("least_loaded_random", fx.deps);
  const auto counts = fx.counts(*policy, 30000);
  CHECK_EQ(counts[1], 0);
  CHECK_EQ(counts[3], 0);
  for (int server : {0, 2, 4}) CHECK(counts[server] > 9500 && counts[server] < 10500);
}

TEST(factory_rejects_bad_input) {
  Fixture fx(3);
  bool threw = false;
  try {
    lb::make_policy("nope", fx.deps);
  } catch (const std::invalid_argument&) {
    threw = true;
  }
  CHECK(threw);

  lb::PolicyDeps no_servers = fx.deps;
  no_servers.servers = nullptr;
  CHECK_THROWS(lb::make_policy("random", no_servers));

  lb::PolicyDeps no_state = fx.deps;
  no_state.state = nullptr;
  CHECK_THROWS(lb::make_policy("least_loaded", no_state));

  lb::PolicyDeps no_transport = fx.deps;
  no_transport.transport = nullptr;
  for (const std::string name : {"prequal", "linear", "c3", "yarp_po2c"})
    CHECK_THROWS(lb::make_policy(name, no_transport));
}

TEST(factory_fills_prequal_num_servers) {
  Fixture fx(5);
  fx.deps.pool.num_servers = 0;
  auto p = lb::make_policy("prequal", fx.deps);
  auto* pq = dynamic_cast<lb::PrequalPolicy*>(p.get());
  REQUIRE(pq != nullptr);
  CHECK_EQ(pq->pool().params().num_servers, 5u);
}

// ---------------------------------------------------------------- random

TEST(random_is_uniform) {
  Fixture fx(4);
  lb::RandomPolicy p(fx.deps);
  std::vector<int> c = fx.counts(p, 40000);
  REQUIRE(c.size() == 4u);
  for (int v : c) CHECK(v > 9000 && v < 11000);
}

TEST(random_skips_unhealthy) {
  Fixture fx(4);
  fx.state.mark_unhealthy(1);
  lb::RandomPolicy p(fx.deps);
  std::vector<int> c = fx.counts(p, 6000);
  REQUIRE(c.size() == 4u);
  CHECK_EQ(c[1], 0);
  for (int i : {0, 2, 3}) CHECK(c[i] > 1600);
}

// ---------------------------------------------------------------- round robin

TEST(round_robin_cycles_evenly) {
  Fixture fx(4);
  lb::RoundRobinPolicy p(fx.deps);
  int prev = p.select();
  for (int i = 0; i < 20; ++i) {
    int s = p.select();
    CHECK_EQ(s, (prev + 1) % 4);
    prev = s;
  }
  std::vector<int> c = fx.counts(p, 400);
  REQUIRE(c.size() == 4u);
  for (int v : c) CHECK_EQ(v, 100);
}

TEST(round_robin_skips_unhealthy) {
  Fixture fx(4);
  fx.state.mark_unhealthy(2);
  lb::RoundRobinPolicy p(fx.deps);
  std::vector<int> c = fx.counts(p, 300);
  REQUIRE(c.size() == 4u);
  CHECK_EQ(c[2], 0);
  for (int i : {0, 1, 3}) CHECK(c[i] >= 75);
}

TEST(round_robin_concurrent_exact_balance) {
  Fixture fx(4);
  lb::RoundRobinPolicy p(fx.deps);
  std::vector<std::atomic<int>> c(4);
  std::vector<std::thread> ts;
  for (int t = 0; t < 8; ++t) {
    ts.emplace_back([&] {
      for (int i = 0; i < 4000; ++i) c[p.select()].fetch_add(1);
    });
  }
  for (auto& t : ts) t.join();
  // An atomic counter mod n hands out exactly n-way balanced indices.
  for (auto& v : c) CHECK_EQ(v.load(), 8000);
}

// ---------------------------------------------------------------- wrr

TEST(wrr_diagnostics_preserve_static_choices_and_weight_shares) {
  Fixture fx(3, {5, 1, 1}, false);
  lb::WrrPolicy plain(fx.deps), observed(fx.deps);
  for (int i = 0; i < 21; ++i) {
    lb::SelectionInfo info;
    const int chosen = observed.select_observed(&info);
    CHECK_EQ(chosen, plain.select());
    CHECK_NEAR(info.wrr_selected_weight, fx.servers[chosen].weight, 1e-9);
    CHECK_NEAR(info.wrr_selected_weight_share, fx.servers[chosen].weight / 7, 1e-9);
    CHECK(info.wrr_weights_cv > 0);
    CHECK_EQ(info.wrr_telemetry_age_us, -1);
    CHECK_EQ(info.wrr_static_fallback, -1);
  }
}

TEST(wrr_diagnostics_distinguish_latest_telemetry_from_used_weight_report_and_fallback) {
  Fixture fx(2);
  lb::WrrPolicy initial(fx.deps, std::chrono::hours(1));
  lb::SelectionInfo info;
  initial.select_observed(&info);
  CHECK_EQ(info.wrr_static_fallback, 1);
  CHECK_EQ(info.wrr_weight_report_age_us, -1);
  lb::WrrPolicy p(fx.deps, std::chrono::hours(1));
  const auto now = clock_utils::now();
  for (int i : {0, 1}) {
    p.on_telemetry(i, {0, 0, 1, 0, 1000000}, now - std::chrono::seconds(1));
    p.on_telemetry(i, {100, i ? 100000u : 10000u, 1000001, 0, 1000000},
                   now - std::chrono::milliseconds(200));
  }
  p.recompute_weights(now);
  p.on_telemetry(0, {200, 20000, 2000001, 0, 1000000},
                 now - std::chrono::milliseconds(50));
  CHECK_EQ(p.select_observed(&info), 0);
  CHECK_EQ(info.wrr_static_fallback, 0);
  CHECK(info.wrr_telemetry_age_us >= 50000);
  CHECK(info.wrr_weight_report_age_us - info.wrr_telemetry_age_us == 150000);
  CHECK_NEAR(info.wrr_selected_weight_share, 10. / 11, 1e-9);
  CHECK_NEAR(info.wrr_weights_cv, 9. / 11, 1e-9);
  p.on_telemetry(0, {300, 30000, 3000001, 0, 1000000}, now - std::chrono::seconds(5));
  p.on_telemetry(1, {200, 200000, 2000001, 0, 1000000}, now - std::chrono::seconds(5));
  p.recompute_weights(now);
  p.select_observed(&info);
  CHECK_EQ(info.wrr_static_fallback, 1);
  CHECK_EQ(info.wrr_weight_report_age_us, -1);
  CHECK(info.wrr_telemetry_age_us >= 5000000);
  CHECK_NEAR(info.wrr_selected_weight_share, .5, 1e-9);
}

TEST(wrr_static_weights_exact_proportions) {
  Fixture fx(4, {1, 2, 3, 4}, /*wrr_dynamic=*/false);
  lb::WrrPolicy p(fx.deps);
  CHECK(!p.dynamic());
  CHECK(p.weights() == (std::vector<double>{1, 2, 3, 4}));
  // Smooth WRR is exact over every full cycle of sum(weights) picks.
  for (int cycle = 0; cycle < 5; ++cycle) {
    std::vector<int> c = fx.counts(p, 10);
    REQUIRE(c.size() == 4u);
    CHECK(c == (std::vector<int>{1, 2, 3, 4}));
  }
}

TEST(wrr_static_is_smooth) {
  // nginx's example: weights {5,1,1} -> a a b a c a a (no long runs of 'a').
  Fixture fx(3, {5, 1, 1}, false);
  lb::WrrPolicy p(fx.deps);
  std::vector<int> seq;
  for (int i = 0; i < 7; ++i) seq.push_back(p.select());
  CHECK(seq == (std::vector<int>{0, 0, 1, 0, 2, 0, 0}));
}

TEST(wrr_skips_unhealthy) {
  Fixture fx(4, {1, 2, 3, 4}, false);
  fx.state.mark_unhealthy(3);
  lb::WrrPolicy p(fx.deps);
  std::vector<int> c = fx.counts(p, 600);
  REQUIRE(c.size() == 4u);
  CHECK_EQ(c[3], 0);
  CHECK(c[0] > 70 && c[0] < 130);    // ~100
  CHECK(c[1] > 170 && c[1] < 230);   // ~200
  CHECK(c[2] > 270 && c[2] < 330);   // ~300
}

TEST(wrr_dynamic_without_data_uses_static_weights) {
  Fixture fx(3, {1, 2, 1}, true);
  lb::WrrPolicy p(fx.deps);
  CHECK(p.dynamic());
  p.recompute_weights();
  CHECK(p.weights() == (std::vector<double>{1, 2, 1}));
  std::vector<int> c = fx.counts(p, 400);
  REQUIRE(c.size() == 3u);
  CHECK(c[1] > 180 && c[1] < 220);
}

TEST(wrr_cpu_mode_ignores_client_latency_proxy) {
  Fixture fx(2);
  fx.complete(0, 100, true, 20);
  fx.complete(1, 1000, true, 20);
  lb::WrrPolicy p(fx.deps);
  p.recompute_weights();
  CHECK(p.weights() == (std::vector<double>{1, 1}));
}

TEST(wrr_latency_mode_preserves_previous_windowed_feedback) {
  Fixture fx(2);
  fx.deps.wrr_weight_mode = "latency";
  fx.complete(0, 100, true, 20);
  fx.complete(1, 1000, true, 20);
  lb::WrrPolicy p(fx.deps);
  p.recompute_weights();
  CHECK_NEAR(p.weights()[0] / p.weights()[1], 10.0, 1e-9);
  for (int i = 0; i < 20; ++i) {
    fx.complete(0, 100, true);
    fx.complete(1, 1000, i % 2 == 0);
  }
  p.recompute_weights();
  CHECK_NEAR(p.weights()[0] / p.weights()[1], 20.0, 1e-9);
  p.recompute_weights(); // no data: recovery from 0.5 toward 1
  CHECK_NEAR(p.weights()[0] / p.weights()[1], 10.0 / 0.75, 1e-9);
  p.start();
  p.stop();
  CHECK_EQ(p.probe_stats().sent, 0u);
}

TEST(wrr_dynamic_favours_fast_servers) {
  Fixture fx(2, {1, 1}, true);
  lb::WrrPolicy p(fx.deps);
  p.on_telemetry(0, {0, 0, 1, 0, 1000000});
  p.on_telemetry(1, {0, 0, 1, 0, 1000000});
  p.on_telemetry(0, {100, 10000, 1000001, 0, 1000000});
  p.on_telemetry(1, {100, 100000, 1000001, 0, 1000000});
  p.recompute_weights();
  std::vector<double> w = p.weights();
  REQUIRE(w.size() == 2u);
  CHECK(w[0] > 0 && w[1] > 0);
  CHECK_NEAR(w[0] / w[1], 10.0, 0.5);
  std::vector<int> c = fx.counts(p, 1100);
  REQUIRE(c.size() == 2u);
  CHECK(c[0] > 950 && c[1] > 50);   // ~1000 : 100, slow server still gets some
}

TEST(wrr_dynamic_penalises_errors) {
  Fixture fx(2, {1, 1}, true);
  lb::WrrPolicy p(fx.deps);
  p.on_telemetry(0, {0, 0, 1, 0, 1000000});
  p.on_telemetry(1, {0, 0, 1, 0, 1000000});
  p.on_telemetry(0, {100, 500000, 1000001, 0, 1000000});
  p.on_telemetry(1, {50, 500000, 1000001, 0, 1000000});
  p.recompute_weights();
  std::vector<double> w = p.weights();
  REQUIRE(w.size() == 2u);
  CHECK(w[0] > w[1]);
  CHECK_NEAR(w[1] / w[0], 0.5, 0.1);
}

TEST(wrr_dynamic_recomputes_inside_select) {
  Fixture fx(2, {1, 1}, true);
  lb::WrrPolicy p(fx.deps, std::chrono::milliseconds(1));
  std::vector<int> before = fx.counts(p, 200);   // no data yet: static 1:1
  REQUIRE(before.size() == 2u);
  CHECK_EQ(before[0], 100);
  p.on_telemetry(0, {0, 0, 1, 0, 1000000});
  p.on_telemetry(1, {0, 0, 1, 0, 1000000});
  p.on_telemetry(0, {100, 10000, 1000001, 0, 1000000});
  p.on_telemetry(1, {100, 100000, 1000001, 0, 1000000});
  std::this_thread::sleep_for(std::chrono::milliseconds(5));
  std::vector<int> after = fx.counts(p, 1100);
  REQUIRE(after.size() == 2u);
  CHECK(after[0] > 900);
  CHECK_NEAR(p.weights()[0] / p.weights()[1], 10.0, 0.5);
}

TEST(wrr_telemetry_allocation_resets_and_staleness) {
  Fixture fx(2, {1, 1}, true);
  lb::WrrPolicy p(fx.deps);
  const auto now = clock_utils::now();
  p.on_telemetry(0, {0, 0, 1, 0, 500000}, now);
  p.on_telemetry(1, {0, 0, 1, 0, 1000000}, now);
  p.on_telemetry(0, {100, 500000, 1000001, 0, 500000}, now);
  p.on_telemetry(1, {100, 500000, 1000001, 0, 1000000}, now);
  p.recompute_weights(now);
  CHECK_NEAR(p.weights()[1] / p.weights()[0], 2.0, 1e-9);
  p.recompute_weights(now + std::chrono::seconds(3));
  CHECK(p.weights() == (std::vector<double>{1, 1}));
  // Counter regression is a new baseline, never an unsigned delta.
  p.on_telemetry(0, {1, 1, 2, 0, 1000000}, now);
  p.on_telemetry(1, {1, 1, 2, 0, 0}, now);
  p.recompute_weights(now);
  CHECK(p.weights() == (std::vector<double>{1, 1}));
}

TEST(wrr_zero_successful_qps_is_not_missing_telemetry) {
  Fixture fx(2);
  lb::WrrPolicy p(fx.deps);
  p.on_telemetry(0, {0, 0, 1, 0, 1000000});
  p.on_telemetry(1, {0, 0, 1, 0, 1000000});
  p.on_telemetry(0, {100, 100000, 1000001, 0, 1000000});
  p.on_telemetry(1, {0, 100000, 1000001, 0, 1000000});
  p.recompute_weights();
  CHECK(p.weights()[1] < p.weights()[0] * 0.001);
}

TEST(wrr_slow_report_cadence_keeps_reports_valid_between_rounds) {
  Fixture fx(2);
  fx.deps.wrr_report_ms = 10000;
  lb::WrrPolicy p(fx.deps);
  const auto now = clock_utils::now();
  p.on_telemetry(0, {0, 0, 1, 0, 1000000}, now);
  p.on_telemetry(1, {0, 0, 1, 0, 1000000}, now);
  p.on_telemetry(0, {100, 10000, 1000001, 0, 1000000}, now);
  p.on_telemetry(1, {100, 100000, 1000001, 0, 1000000}, now);
  p.recompute_weights(now + std::chrono::seconds(11));
  CHECK_NEAR(p.weights()[0] / p.weights()[1], 10., 1e-9);
  p.recompute_weights(now + std::chrono::seconds(31));
  CHECK(p.weights() == (std::vector<double>{1, 1}));
}

TEST(report_budget_matches_queries_and_idle_probes_without_scaling_twice) {
  const auto idle = std::chrono::milliseconds(100);
  CHECK_NEAR(lb::PolicyPoller::matched_interval_ms(100, 0, 3, idle), 10000., 1e-9);
  const double reports = 3 * 5 + 5 / std::expm1(.5);
  CHECK_NEAR(lb::PolicyPoller::matched_interval_ms(100, 5, 3, idle),
             1000 * 100 / reports, 1e-9);
  CHECK_EQ(lb::PolicyPoller::matched_interval_ms(100, 0, 3, clock_utils::Duration::zero()), 0.);
}

TEST(wrr_static_mode_ignores_state) {
  Fixture fx(2, {1, 3}, false);
  fx.complete(0, 10.0, true, 20);
  fx.complete(1, 10000.0, true, 20);
  lb::WrrPolicy p(fx.deps);
  p.recompute_weights();
  CHECK(p.weights() == (std::vector<double>{1, 3}));
}

TEST(wrr_does_not_accept_probe_reply_as_telemetry) {
  test_support::FakeBackend backend;
  REQUIRE(backend.start());
  Fixture fx(1);
  fx.servers[0].endpoint = backend.endpoint();
  lb::WrrPolicy p(fx.deps);
  p.start();
  const auto deadline = clock_utils::now() + std::chrono::seconds(2);
  while (p.telemetry_stats().failed == 0 && clock_utils::now() < deadline)
    std::this_thread::sleep_for(std::chrono::milliseconds(5));
  p.stop();
  CHECK(p.telemetry_stats().sent > 0);
  CHECK(p.telemetry_stats().failed > 0);
  CHECK_EQ(p.telemetry_stats().received, 0u);
  CHECK_EQ(p.probe_stats().sent, 0u);
  CHECK_EQ(p.probe_stats().received, 0u);
  CHECK_EQ(p.probe_stats().failed, 0u);
  p.recompute_weights();
  CHECK_EQ(p.weights()[0], 1.0);
}

// ---------------------------------------------------------------- least loaded

TEST(least_loaded_picks_min_rif_cyclic_nearest_ties) {
  Fixture fx(4);
  // RIF = {3, 1, 2, 1}
  for (int i = 0; i < 3; ++i) fx.state.on_send(0);
  fx.state.on_send(1);
  fx.state.on_send(2);
  fx.state.on_send(2);
  fx.state.on_send(3);
  lb::LeastLoadedPolicy p(fx.deps);
  std::vector<int> c = fx.counts(p, 2000);
  REQUIRE(c.size() == 4u);
  CHECK_EQ(c[0], 0);
  CHECK_EQ(c[2], 0);
  CHECK_EQ(c[1], 1000);
  CHECK_EQ(c[3], 1000);
  for (int i = 0; i < 10; ++i) {
    CHECK_EQ(p.select(), 1);
    CHECK_EQ(p.select(), 3);
  }
}

TEST(least_loaded_tracks_inflight) {
  Fixture fx(3);
  lb::LeastLoadedPolicy p(fx.deps);
  // Sending to whatever it picks without completing spreads load evenly.
  std::vector<int> c(3, 0);
  for (int i = 0; i < 30; ++i) {
    int s = p.select();
    REQUIRE(s >= 0 && s < 3);
    ++c[s];
    fx.state.on_send(s);
  }
  CHECK(c == (std::vector<int>{10, 10, 10}));
  CHECK_EQ(fx.state.total_rif(), 30);
}

TEST(least_loaded_uses_both_directions_on_circle) {
  Fixture fx(8);
  lb::LeastLoadedPolicy p(fx.deps);
  CHECK_EQ(p.select(), 0);
  for (int i = 0; i < 7; ++i) fx.state.on_send(i);
  CHECK_EQ(p.select(), 7);
  fx.state.on_complete(0, 1, true);
  fx.state.on_complete(5, 1, true);
  // From 7, server 0 is one step backward around the circle; 5 is two.
  CHECK_EQ(p.select(), 0);
  CHECK_EQ(p.select(), 7); // skip the last choice when another minimum exists
}

TEST(linear_uses_full_pool_weights_and_commits_only_actual_sends) {
  Fixture fx(5);
  fx.deps.linear_alpha_us = 100;
  fx.deps.pool.r_remove = 0;
  fx.deps.pool.q_rif = 0;
  lb::PrequalPolicy linear(fx.deps, "linear"), hcl(fx.deps);
  auto now = clock_utils::now();
  std::vector<lb::Probe> probes{{0, 0, 300, now}, {1, 2, 10, now},
                               {2, 5, 500, now}, {3, 5, 500, now}, {4, 5, 500, now}};
  for (const auto& probe : probes) {
    linear.pool().add(probe);
    hcl.pool().add(probe);
  }
  CHECK_EQ(hcl.select(), 0); // HCL with no cold servers prefers smallest RIF.
  for (int i = 0; i < 20; ++i) CHECK_EQ(linear.select(), 1); // 105us < 150us
  CHECK_EQ(linear.pool().snapshot()[1].uses, 0);
  linear.on_send(1);
  auto snapshot = linear.pool().snapshot();
  CHECK_EQ(snapshot[1].uses, 1);
  CHECK_EQ(snapshot[1].rif, 3u);
  CHECK_EQ(linear.select(), 0); // now 155us > 150us
}

TEST(linear_calibrated_weight_changes_the_latency_rif_tradeoff) {
  Fixture fx(2);
  fx.deps.linear_alpha_us = 100;
  for (double weight : {0.0, 0.1, 1.0}) {
    fx.deps.linear_lambda = weight;
    lb::PrequalPolicy policy(fx.deps, "linear");
    const auto now = clock_utils::now();
    policy.pool().add({0, 0, 300, now});
    policy.pool().add({1, 2, 10, now});
    CHECK_EQ(policy.select(), weight == 1 ? 0 : 1);
  }
}

TEST(c3_cubic_fresh_queue_feedback_and_client_isolation) {
  Fixture fx(2), other(2);
  fx.deps.pool.r_remove = 0;
  fx.deps.num_clients = 10;
  lb::PrequalPolicy c3(fx.deps, "c3"), isolated(other.deps, "c3");
  auto now = clock_utils::now();
  for (auto* p : {&c3, &isolated}) {
    p->pool().add({0, 1, 10, now});
    p->pool().add({1, 0, 60, now});
  }
  CHECK_EQ(c3.select(), 1); // 2^3 * 10 = 80, versus 60
  c3.pool().add({0, 0, 10, now}); // queue EWMA: (1 + 0)/2 = .5
  for (int i = 0; i < 20; ++i) CHECK_EQ(c3.select(), 0); // 1.5^3 * 10 = 33.75
  CHECK_EQ(isolated.select(), 1);
  c3.on_response(0, 100, 1000000, 10); // use service, not queued server time
  CHECK_EQ(c3.select(), 1); // (100-10) + 33.75
  c3.on_response(0, 20, 1000000, 10);
  CHECK_EQ(c3.select(), 1); // rpc EWMA=60; score=83.75
  c3.on_response(0, 20, 1000000, 10);
  CHECK_EQ(c3.select(), 1); // rpc EWMA=40; score=63.75
  c3.on_response(0, 20, 1000000, 10);
  CHECK_EQ(c3.select(), 0); // rpc EWMA=30; score=53.75
  fx.state.on_send(0);
  CHECK_EQ(c3.select(), 1); // outstanding client RIF multiplied by 10 clients
  fx.state.on_complete(0, 1, true);
  CHECK_EQ(c3.select(), 0);
  CHECK_EQ(isolated.select(), 1);
}

TEST(c3_missing_service_and_zero_probe_latency_are_safe) {
  Fixture fx(2);
  lb::PrequalPolicy c3(fx.deps, "c3");
  auto now = clock_utils::now();
  c3.pool().add({0, 0, 0, now});
  c3.pool().add({1, 0, 50, now});
  CHECK_EQ(c3.select(), 0);
  c3.on_response(0, 10, 5, 0);
  CHECK_EQ(c3.select(), 0);
  c3.on_response(0, 1000, 0, 0);
  CHECK_EQ(c3.select(), 1);
}

TEST(yarp_cached_total_rif_ttl_and_client_isolation) {
  Fixture fx(2), other(2);
  lb::YarpPo2cPolicy p(fx.deps), isolated(other.deps);
  auto now = clock_utils::now();
  p.on_probe(0, 0, now);
  p.on_probe(1, 100, now);
  isolated.on_probe(0, 100, now);
  isolated.on_probe(1, 0, now);
  for (int i = 0; i < 20; ++i) fx.state.on_send(0);
  for (int i = 0; i < 50; ++i) {
    CHECK_EQ(p.select(), 0); // ignores client-local RIF and uses cached total RIF
    CHECK_EQ(isolated.select(), 1);
  }
  p.on_probe(0, 100, now);
  p.on_probe(1, 0, now);
  CHECK_EQ(p.select(), 1);
  p.on_probe(0, 0, now - std::chrono::seconds(3));
  p.on_probe(1, 100, now - std::chrono::seconds(3));
  auto counts = fx.counts(p, 1000);
  CHECK(counts[0] > 400 && counts[1] > 400);
}

TEST(yarp_power_of_n_selects_cached_minima_and_reports_cache_age_bounds) {
  Fixture fx(10);
  const auto received = clock_utils::now() - std::chrono::milliseconds(20);
  const auto began = received - std::chrono::milliseconds(2);
  for (int d : {1, 2, 3, 5, 10}) {
    lb::YarpPo2cPolicy policy(fx.deps, d);
    for (int server = 0; server < 10; ++server) {
      policy.on_probe(server, server, received, began);
      fx.state.on_send(server);
    }
    for (int i = 0; i < 50; ++i) {
      lb::SelectionInfo info;
      const int chosen = policy.select_observed(&info);
      CHECK(!info.cache_fallback);
      CHECK_EQ(info.candidates.size(), static_cast<size_t>(d));
      CHECK_EQ(std::set<int>(info.candidates.begin(), info.candidates.end()).size(),
               info.candidates.size());
      CHECK_EQ(info.selected_cache_rif, *std::min_element(info.cache_rifs.begin(), info.cache_rifs.end()));
      CHECK_EQ(info.selected_cache_rif, chosen);
      CHECK_EQ(info.local_rif, fx.state.rif(chosen));
      CHECK(info.selected_cache_age_us >= 20000);
      CHECK_EQ(info.selected_cache_age_upper_us - info.selected_cache_age_us, 2000);
      for (size_t j = 0; j < info.candidates.size(); ++j) {
        CHECK_EQ(info.cache_rifs[j], info.candidates[j]);
        CHECK_EQ(info.cache_age_upper_us[j] - info.cache_age_us[j], 2000);
      }
      if (d == 10) CHECK_EQ(chosen, 0);
    }
  }
}

TEST(yarp_unknown_and_expired_cache_is_explicit_and_two_choice_rng_is_preserved) {
  Fixture fx(10);
  lb::YarpPo2cPolicy empty(fx.deps, 10);
  lb::SelectionInfo info;
  empty.select_observed(&info);
  CHECK(info.cache_fallback);
  CHECK_EQ(info.selected_cache_rif, -1);
  CHECK_EQ(info.selected_cache_age_us, -1);
  CHECK_EQ(info.selected_cache_age_upper_us, -1);
  for (auto rif : info.cache_rifs) CHECK_EQ(rif, -1);
  auto expired = clock_utils::now() - std::chrono::seconds(3);
  for (int server = 0; server < 10; ++server) empty.on_probe(server, server, expired);
  empty.select_observed(&info);
  CHECK(info.cache_fallback);
  CHECK(info.selected_cache_age_us >= 3'000'000);

  lb::YarpPo2cPolicy pair(fx.deps);
  for (int server = 0; server < 10; ++server) pair.on_probe(server, server % 2);
  std::mt19937_64 reference(lb::derive_seed(fx.deps.seed, lb::seed_stream::kPolicy));
  for (int i = 0; i < 100; ++i) {
    auto pick = lb::sample_without_replacement(10, 2, reference);
    const int a = static_cast<int>(pick[0]), b = static_cast<int>(pick[1]);
    int expected;
    if (a % 2 == b % 2) {
      std::uniform_int_distribution<int> coin(0, 1);
      expected = coin(reference) ? a : b;
    } else expected = a % 2 < b % 2 ? a : b;
    CHECK_EQ(pair.select_observed(&info), expected);
    CHECK(info.candidates == (std::vector<int>{a, b}));
  }
}

TEST(yarp_polling_refreshes_cache_without_query_path_probes) {
  test_support::FakeBackend a, b;
  a.set_probe_reply(0, 100);
  b.set_probe_reply(100, 100);
  REQUIRE(a.start());
  REQUIRE(b.start());
  Fixture fx(2);
  fx.servers[0].endpoint = a.endpoint();
  fx.servers[1].endpoint = b.endpoint();
  lb::YarpPo2cPolicy p(fx.deps);
  p.start();
  auto deadline = clock_utils::now() + std::chrono::seconds(2);
  while (p.probe_stats().received < 2 && clock_utils::now() < deadline)
    std::this_thread::sleep_for(std::chrono::milliseconds(2));
  p.stop();
  REQUIRE(p.probe_stats().received >= 2);
  auto sent = p.probe_stats().sent;
  a.set_probe_reply(100, 100);
  b.set_probe_reply(0, 100);
  for (int i = 0; i < 50; ++i) CHECK_EQ(p.select(), 0);
  CHECK_EQ(p.probe_stats().sent, sent);
  p.start();
  deadline = clock_utils::now() + std::chrono::seconds(2);
  while (p.probe_stats().received < sent + 2 && clock_utils::now() < deadline)
    std::this_thread::sleep_for(std::chrono::milliseconds(2));
  p.stop();
  REQUIRE(p.probe_stats().received >= sent + 2);
  CHECK_EQ(p.select(), 1);
}

TEST(yarp_matched_budget_changes_with_offered_rate_and_pauses_without_idle_probes) {
  test_support::FakeBackend a, b;
  REQUIRE(a.start());
  REQUIRE(b.start());
  Fixture fx(2);
  fx.servers[0].endpoint = a.endpoint();
  fx.servers[1].endpoint = b.endpoint();
  fx.deps.yarp_poll_ms = 0;
  fx.deps.probe.r_probe = 1.5;
  fx.deps.probe.idle_probe_interval = std::chrono::milliseconds(0);
  lb::YarpPo2cPolicy p(fx.deps);
  p.start();
  std::this_thread::sleep_for(std::chrono::milliseconds(30));
  CHECK_EQ(p.probe_stats().sent, 0u);
  p.on_rate(100);
  auto end = clock_utils::now() + std::chrono::milliseconds(600);
  while (clock_utils::now() < end) {
    p.on_rate(100); // repeated rate updates must not trigger extra polling rounds
    std::this_thread::sleep_for(std::chrono::milliseconds(5));
  }
  auto fast = p.probe_stats().sent;
  CHECK(fast >= 65 && fast <= 105); // 1.5 * 100 QPS * .6 seconds = 90 probes
  p.on_rate(25);
  std::this_thread::sleep_for(std::chrono::milliseconds(600));
  auto slow = p.probe_stats().sent - fast;
  CHECK(slow >= 14 && slow <= 32);
  p.on_rate(0);
  std::this_thread::sleep_for(std::chrono::milliseconds(30));
  auto paused = p.probe_stats().sent;
  std::this_thread::sleep_for(std::chrono::milliseconds(100));
  CHECK_EQ(p.probe_stats().sent, paused);
  p.stop(); // a paused poller must still wake for shutdown
}

TEST(yarp_matched_budget_includes_idle_probes_and_fixed_mode_ignores_rate) {
  test_support::FakeBackend a, b;
  REQUIRE(a.start());
  REQUIRE(b.start());
  for (double interval : {0.0, 500.0}) {
    Fixture fx(2);
    fx.servers[0].endpoint = a.endpoint();
    fx.servers[1].endpoint = b.endpoint();
    fx.deps.yarp_poll_ms = interval;
    fx.deps.probe.idle_probe_interval = std::chrono::milliseconds(50);
    lb::YarpPo2cPolicy p(fx.deps);
    p.on_rate(interval == 0 ? 0 : 1000);
    p.start();
    std::this_thread::sleep_for(std::chrono::milliseconds(600));
    p.stop();
    auto probes = p.probe_stats().received;
    if (interval == 0) CHECK(probes >= 8 && probes <= 16); // idle budget is 20 probes/s
    else CHECK(probes >= 2 && probes <= 4);
  }
}

TEST(least_loaded_skips_unhealthy_even_if_idle) {
  Fixture fx(3);
  fx.state.on_send(1);
  fx.state.on_send(2);
  fx.state.mark_unhealthy(0);   // RIF 0 but unhealthy
  lb::LeastLoadedPolicy p(fx.deps);
  std::vector<int> c = fx.counts(p, 500);
  REQUIRE(c.size() == 3u);
  CHECK_EQ(c[0], 0);
}

// ---------------------------------------------------------------- ll_po2c

TEST(ll_po2c_two_servers_always_picks_lower) {
  Fixture fx(2);
  fx.state.on_send(0);
  lb::LlPo2cPolicy p(fx.deps);
  std::vector<int> c = fx.counts(p, 500);
  REQUIRE(c.size() == 2u);
  CHECK_EQ(c[1], 500);
}

TEST(ll_po2c_choice_distribution) {
  Fixture fx(4);
  // RIF = {0, 1, 2, 3}. Server 3 always loses its pair; server 0 wins
  // whenever sampled: P = 1 - C(3,2)/C(4,2) = 1/2. Server 1: pairs {1,2},{1,3}
  // -> 1/3. Server 2: pair {2,3} -> 1/6.
  for (int s = 1; s < 4; ++s)
    for (int k = 0; k < s; ++k) fx.state.on_send(s);
  lb::LlPo2cPolicy p(fx.deps);
  const int n = 30000;
  std::vector<int> c = fx.counts(p, n);
  REQUIRE(c.size() == 4u);
  CHECK_EQ(c[3], 0);
  CHECK_NEAR(c[0] / double(n), 0.5, 0.03);
  CHECK_NEAR(c[1] / double(n), 1.0 / 3, 0.03);
  CHECK_NEAR(c[2] / double(n), 1.0 / 6, 0.03);
}

TEST(ll_po2c_uniform_when_equal) {
  Fixture fx(4);
  lb::LlPo2cPolicy p(fx.deps);
  std::vector<int> c = fx.counts(p, 20000);
  REQUIRE(c.size() == 4u);
  for (int v : c) CHECK(v > 4400 && v < 5600);
}

TEST(ll_po2c_single_healthy) {
  Fixture fx(3);
  fx.state.mark_unhealthy(0);
  fx.state.mark_unhealthy(2);
  lb::LlPo2cPolicy p(fx.deps);
  std::vector<int> c = fx.counts(p, 100);
  REQUIRE(c.size() == 3u);
  CHECK_EQ(c[1], 100);
}

// ---------------------------------------------------------------- all baselines

TEST(all_baselines_skip_unhealthy) {
  for (const std::string& name : kBaselines) {
    Fixture fx(4, {1, 1, 1, 1});
    fx.state.mark_unhealthy(2);
    auto p = lb::make_policy(name, fx.deps);
    std::vector<int> c = fx.counts(*p, 400);
    REQUIRE(c.size() == 4u);
    if (c[2] != 0) std::fprintf(stderr, "    policy %s picked an unhealthy server\n", name.c_str());
    CHECK_EQ(c[2], 0);
  }
}

TEST(all_policies_fail_open_when_all_unhealthy) {
  for (const std::string& name : lb::policy_names()) {
    Fixture fx(3);
    for (int i = 0; i < 3; ++i) fx.state.mark_unhealthy(i);
    auto p = lb::make_policy(name, fx.deps);
    for (int i = 0; i < 50; ++i) {
      int s = p->select();
      CHECK(s >= 0 && s < 3);
    }
  }
}

TEST(all_policies_single_server) {
  for (const std::string& name : lb::policy_names()) {
    Fixture fx(1);
    auto p = lb::make_policy(name, fx.deps);
    for (int i = 0; i < 20; ++i) CHECK_EQ(p->select(), 0);
  }
}

TEST(all_policies_concurrent_smoke) {
  for (const std::string& name : lb::policy_names()) {
    Fixture fx(5, {1, 2, 3, 4, 5});
    auto p = lb::make_policy(name, fx.deps);
    std::atomic<int> bad{0};
    std::vector<std::thread> ts;
    for (int t = 0; t < 8; ++t) {
      ts.emplace_back([&, t] {
        for (int i = 0; i < 3000; ++i) {
          int s = p->select();
          if (s < 0 || s >= 5) {
            bad.fetch_add(1);
            continue;
          }
          fx.state.on_send(s);
          p->on_send(s);
          double lat = 100.0 * (s + 1);
          bool ok = (i + t) % 17 != 0;
          fx.state.on_complete(s, lat, ok);
          p->on_complete(s, lat, ok);
        }
      });
    }
    for (auto& t : ts) t.join();
    if (bad.load() != 0) std::fprintf(stderr, "    policy %s returned bad index\n", name.c_str());
    CHECK_EQ(bad.load(), 0);
    CHECK_EQ(fx.state.total_rif(), 0);
  }
}

TEST(seeded_policies_are_reproducible) {
  for (const std::string& name : {std::string("random"), std::string("ll_po2c")}) {
    Fixture a(6), b(6);
    auto pa = lb::make_policy(name, a.deps);
    auto pb = lb::make_policy(name, b.deps);
    for (int i = 0; i < 200; ++i) CHECK_EQ(pa->select(), pb->select());
  }
}

// ---------------------------------------------------------------- router

TEST(router_basics) {
  lb::RouterConfig cfg;
  cfg.policy = "least_loaded";
  lb::Router r(make_servers(3), cfg, transport::make_tcp());
  r.start();
  CHECK_EQ(r.policy_name(), std::string("least_loaded"));
  CHECK_EQ(r.servers().size(), 3u);
  CHECK_EQ(r.state().size(), 3u);

  int s = r.route();
  REQUIRE(s >= 0 && s < 3);
  r.on_send(s);
  CHECK_EQ(r.state().rif(s), 1);
  // least_loaded sees the router's accounting immediately.
  int s2 = r.route();
  CHECK(s2 != s);
  r.on_complete(s, 250.0, true);
  CHECK_EQ(r.state().rif(s), 0);
  CHECK_EQ(r.state().successes(s), 1u);
  CHECK(r.state().has_latency(s));

  lb::ProbeStats ps = r.probe_stats();
  CHECK_EQ(ps.sent, 0u);
  r.stop();
  r.stop();   // idempotent
}

TEST(router_applies_health_params) {
  lb::RouterConfig cfg;
  cfg.policy = "round_robin";
  cfg.unhealthy_after = 2;
  cfg.cooldown = std::chrono::seconds(30);
  cfg.ewma_alpha = 0.5;
  lb::Router r(make_servers(2), cfg, transport::make_tcp());
  CHECK_NEAR(r.state().params().ewma_alpha, 0.5, 1e-12);
  for (int i = 0; i < 2; ++i) {
    r.on_send(0);
    r.on_complete(0, 0, false);
  }
  CHECK(!r.state().is_healthy(0));
  for (int i = 0; i < 20; ++i) CHECK_EQ(r.route(), 1);
}

TEST(router_rejects_bad_config) {
  lb::RouterConfig cfg;
  cfg.policy = "does_not_exist";
  bool threw = false;
  try {
    lb::Router r(make_servers(2), cfg, transport::make_tcp());
  } catch (const std::invalid_argument&) {
    threw = true;
  }
  CHECK(threw);

  lb::RouterConfig ok;
  ok.policy = "random";
  threw = false;
  try {
    lb::Router r(std::vector<lb::ServerInfo>{}, ok, transport::make_tcp());
  } catch (const std::invalid_argument&) {
    threw = true;
  }
  CHECK(threw);
}

TEST(router_every_policy_constructs) {
  for (const std::string& name : lb::policy_names()) {
    lb::RouterConfig cfg;
    cfg.policy = name;
    lb::Router r(make_servers(3), cfg, transport::make_tcp());
    CHECK_EQ(r.policy_name(), name);
    CHECK_EQ(r.policy().name(), name);
    int s = r.route();
    CHECK(s >= 0 && s < 3);
  }
}
