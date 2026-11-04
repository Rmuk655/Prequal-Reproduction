// Workload generator: pure aggregation helpers, then short end-to-end runs
// for every policy against in-process fake backends (record bookkeeping,
// RIF returning to 0, errors, timeouts, drops, CSV output).
#include <algorithm>
#include <chrono>
#include <cstdio>
#include <filesystem>
#include <fstream>
#include <memory>
#include <sstream>
#include <string>
#include <thread>
#include <vector>

#include <unistd.h>

#include "candidate_selection.h"
#include "generator.h"
#include "ramp_schedule.h"
#include "router.h"
#include "support/dead_endpoint.h"
#include "support/fake_backend.h"
#include "test_harness.h"
#include "transport.h"

namespace {

  using namespace std::chrono_literals;

  std::vector<lb::ServerInfo> servers_for(const std::vector<transport::Endpoint>& eps) {
    std::vector<lb::ServerInfo> v;
    for (size_t i = 0; i < eps.size(); ++i) v.push_back({static_cast<int>(i), eps[i], 1.0});
    return v;
  }

  lb::RouterConfig router_config(const std::string& policy) {
    lb::RouterConfig cfg;
    cfg.policy = policy;
    cfg.probe.probe_timeout = 200ms;
    cfg.seed = 5;
    cfg.probe.seed = 5;
    return cfg;
  }

  wg::GeneratorConfig gen_config(double qps, clock_utils::Duration dur, uint64_t seed = 11) {
    wg::GeneratorConfig gc;
    gc.schedule = wg::RampSchedule::constant(qps, dur);
    gc.cost_mean = 100;
    gc.cost_sd = 20;
    gc.seed = seed;
    gc.request_timeout = 1s;
    return gc;
  }

  std::string temp_path() {
    char tmpl[] = "/tmp/mini_prequal_gen_XXXXXX";
    int fd = ::mkstemp(tmpl);
    if (fd >= 0) ::close(fd);
    return tmpl;
  }

  // Invariants every run must satisfy, whatever the policy or failure mode.
  void check_bookkeeping(const wg::Generator& gen, const wg::Summary& s, lb::Router& router) {
    const std::vector<wg::RequestRecord>& recs = gen.records();
    CHECK_EQ(recs.size(), s.sent + s.dropped);
    CHECK_EQ(s.sent, s.ok + s.errors + s.timeouts);

    uint64_t ok = 0, err = 0, to = 0, dropped = 0;
    int64_t prev_sched = -1;
    for (size_t i = 0; i < recs.size(); ++i) {
      const wg::RequestRecord& r = recs[i];
      if (i > 0) CHECK(r.id > recs[i - 1].id);   // id order
      CHECK(r.scheduled_us >= prev_sched);       // arrivals are in time order
      prev_sched = r.scheduled_us;
      CHECK(r.cost >= 1u);
      switch (r.status) {
        case wg::kStatusOk:
          ++ok;
          CHECK(r.server >= 0 && r.server < static_cast<int>(router.servers().size()));
          CHECK(r.latency_us > 0);
          break;
        case wg::kStatusError: ++err; break;
        case wg::kStatusTimeout: ++to; break;
        case wg::kStatusDropped: ++dropped; break;
        default: CHECK(false);
      }
    }
    CHECK_EQ(ok, s.ok);
    CHECK_EQ(err, s.errors);
    CHECK_EQ(to, s.timeouts);
    CHECK_EQ(dropped, s.dropped);
    // Every on_send got its on_complete.
    CHECK_EQ(router.state().total_rif(), 0);
    CHECK(s.duration_s > 0);
  }

}

// ---------------------------------------------------------------- pure helpers

TEST(percentile_sorted_nearest_rank) {
  std::vector<double> v;
  for (int i = 1; i <= 100; ++i) v.push_back(i);
  CHECK_NEAR(wg::percentile_sorted(v, 0.0), 1, 0);
  CHECK_NEAR(wg::percentile_sorted(v, 0.5), 50, 0);
  CHECK_NEAR(wg::percentile_sorted(v, 0.9), 90, 0);
  CHECK_NEAR(wg::percentile_sorted(v, 0.99), 99, 0);
  CHECK_NEAR(wg::percentile_sorted(v, 0.999), 100, 0);   // ceil(99.9) = 100
  CHECK_NEAR(wg::percentile_sorted(v, 1.0), 100, 0);
  CHECK_NEAR(wg::percentile_sorted({}, 0.5), 0, 0);
  CHECK_NEAR(wg::percentile_sorted({7}, 0.99), 7, 0);
  CHECK_NEAR(wg::percentile_sorted({1, 2, 3}, 0.5), 2, 0);   // ceil(1.5) = 2
}

TEST(summarize_counts_and_latencies) {
  std::vector<wg::RequestRecord> recs;
  auto add = [&](int server, double lat, uint8_t st) {
    wg::RequestRecord r;
    r.id = recs.size();
    r.scheduled_us = static_cast<int64_t>(recs.size()) * 1000;
    r.server = server;
    r.cost = 10;
    r.latency_us = lat;
    r.status = st;
    recs.push_back(r);
  };
  for (int i = 1; i <= 10; ++i) add(0, i * 100.0, wg::kStatusOk);   // 100..1000
  add(1, 5.0, wg::kStatusError);
  add(1, 1e6, wg::kStatusTimeout);
  add(1, 1e6, wg::kStatusTimeout);
  add(-1, 0.0, wg::kStatusDropped);

  wg::Summary s = wg::summarize(recs, 2.0);
  CHECK_EQ(s.sent, 13u);
  CHECK_EQ(s.ok, 10u);
  CHECK_EQ(s.errors, 1u);
  CHECK_EQ(s.timeouts, 2u);
  CHECK_EQ(s.dropped, 1u);
  CHECK_NEAR(s.mean_us, 550, 1e-9);   // OK latencies only
  CHECK_NEAR(s.p50_us, 500, 0);
  CHECK_NEAR(s.p90_us, 900, 0);
  CHECK_NEAR(s.p99_us, 1000, 0);
  CHECK_NEAR(s.p999_us, 1000, 0);
  CHECK_NEAR(s.duration_s, 2.0, 0);
  CHECK_NEAR(s.wall_s, 2.0, 0);
  CHECK_NEAR(s.achieved_qps, 6.5, 1e-9);
  CHECK_EQ(s.probes_sent, 0u);

  wg::Summary empty = wg::summarize({}, 1.0);
  CHECK_EQ(empty.sent, 0u);
  CHECK_NEAR(empty.p99_us, 0, 0);
  CHECK_NEAR(empty.mean_us, 0, 0);
}

TEST(write_csv_format) {
  std::vector<wg::RequestRecord> recs(3);
  for (size_t i = 0; i < recs.size(); ++i) {
    recs[i].id = i;
    recs[i].scheduled_us = static_cast<int64_t>(i) * 10;
    recs[i].server = static_cast<int>(i);
    recs[i].cost = 100 + i;
    recs[i].latency_us = 1.5;
    recs[i].status = static_cast<uint8_t>(i);
    recs[i].selection.pool.selected_latency_us = 300;
    recs[i].selection.pool.selected_latency_stale = true;
    recs[i].selection.pool.latency_rif_fallback = false;
    recs[i].selection.pool.selected_probe_age_us = 10000;
    recs[i].selection.pool.selected_probe_uses = 1;
    recs[i].selection.pool.selected_probe_budget = 2;
    recs[i].selection.pool.expired_total = 7;
    recs[i].selection.cache_rifs = {3, 1};
    recs[i].selection.cache_age_us = {1000, 2000};
    recs[i].selection.cache_age_upper_us = {1100, 2100};
    recs[i].selection.selected_cache_rif = 1;
    recs[i].selection.selected_cache_age_us = 2000;
    recs[i].selection.selected_cache_age_upper_us = 2100;
    recs[i].selection.wrr_selected_weight = 1.25;
    recs[i].selection.wrr_selected_weight_share = .125;
    recs[i].selection.wrr_weights_cv = .75;
    recs[i].selection.wrr_telemetry_age_us = 2000;
    recs[i].selection.wrr_weight_report_age_us = 3000;
    recs[i].selection.wrr_static_fallback = 0;
  }
  std::string path = temp_path();
  REQUIRE(wg::write_csv(path, recs));
  CHECK(!std::filesystem::exists(path + ".tmp"));
  std::ifstream in(path);
  std::string line;
  std::vector<std::string> lines;
  while (std::getline(in, line)) lines.push_back(line);
  std::remove(path.c_str());
  REQUIRE(lines.size() == 4u);
  CHECK_EQ(lines[0], std::string("id,scheduled_us,server,cost,latency_us,status,policy,"
                               "dispatch_us,rpc_us,server_latency_us,service_time_us,rif_at_admission,"
                               "logical_client,local_rif,minimum_ties,previous_server,candidate_counts,"
                               "rif_limit,infinite_limit,pool_occupancy,pool_fallback,selected_hot,"
                               "selected_latency_us,selected_latency_stale,latency_rif_fallback,"
                               "selected_probe_age_us,candidate_cache_rifs,candidate_cache_age_us,"
                               "candidate_cache_age_upper_us,selected_cache_rif,selected_cache_age_us,"
                               "selected_cache_age_upper_us,cache_fallback,"
                               "selected_probe_uses,selected_probe_budget,pool_expired_total,"
                               "wrr_selected_weight,wrr_selected_weight_share,wrr_weights_cv,"
                               "wrr_telemetry_age_us,wrr_weight_report_age_us,wrr_static_fallback"));
  CHECK(lines[2].rfind("1,10,1,101,", 0) == 0);
  CHECK(lines[3].find(",1.5,2,") != std::string::npos);
  CHECK(lines[3].find(",300.0,1,0,10000") != std::string::npos);
  CHECK(lines[3].find(",3;1,1000;2000,1100;2100,1,2000,2100,0,1,2,7") != std::string::npos);
  CHECK(lines[3].find(",1.250000,0.125000,0.750000,2000,3000,0") != std::string::npos);

  CHECK(!wg::write_csv("/nonexistent/dir/out.csv", recs));
}

TEST(csv_write_failure_preserves_previous_final_file) {
  const std::string path = temp_path();
  {
    std::ofstream out(path);
    out << "previous completed output\n";
  }
  REQUIRE(::symlink("/dev/full", (path + ".tmp").c_str()) == 0);
  CHECK(!wg::write_csv(path, {}));
  std::ifstream in(path);
  std::string line;
  std::getline(in, line);
  CHECK_EQ(line, std::string("previous completed output"));
  CHECK(std::filesystem::exists(path + ".tmp"));
  std::remove((path + ".tmp").c_str());
  std::remove(path.c_str());
}

TEST(csv_publish_failure_retains_temporary_output) {
  const std::string path = temp_path();
  REQUIRE(std::remove(path.c_str()) == 0);
  REQUIRE(std::filesystem::create_directory(path));
  CHECK(!wg::write_csv(path, {}));
  std::ifstream in(path + ".tmp");
  std::string header;
  std::getline(in, header);
  CHECK(header.rfind("id,scheduled_us,", 0) == 0);
  CHECK(std::filesystem::is_directory(path));
  std::remove((path + ".tmp").c_str());
  std::filesystem::remove(path);
}

TEST(print_summary_mentions_key_fields) {
  wg::Summary s;
  s.sent = 123;
  s.ok = 120;
  s.p99_us = 4567;
  std::ostringstream os;
  wg::print_summary(os, s);
  std::string out = os.str();
  CHECK(!out.empty());
  CHECK(out.find("123") != std::string::npos);
  CHECK(out.find("4567") != std::string::npos);
}

TEST(policy_phases_preserve_dispatch_owner_and_timing) {
  test_support::FakeBackend backend;
  backend.set_fixed_delay(30ms);
  REQUIRE(backend.start());
  std::shared_ptr<transport::Transport> transport = transport::make_tcp();
  lb::Router router(servers_for({backend.endpoint()}), router_config("round_robin"), transport);
  auto cfg = gen_config(300, 150ms);
  cfg.policy_phases = {{0, "round_robin"}, {.075, "random"}};
  cfg.start_us = std::chrono::duration_cast<std::chrono::microseconds>(
      (clock_utils::now() + 50ms).time_since_epoch()).count();
  wg::Generator gen(cfg, router, transport);
  router.start();
  auto result = gen.run();
  router.stop();
  bool before = false, after = false;
  for (const auto& r : gen.records()) {
    if (r.scheduled_us < 75000) {
      CHECK_EQ(r.policy, std::string("round_robin"));
      before = true;
    } else {
      CHECK_EQ(r.policy, std::string("random"));
      after = true;
    }
    CHECK(r.dispatch_us >= r.scheduled_us);
    CHECK(r.rpc_us <= r.latency_us);
    CHECK_EQ(r.server_latency_us, 30000u);
  }
  CHECK(before && after);
  check_bookkeeping(gen, result, router);
}

TEST(csv_failure_fails_the_run) {
  test_support::FakeBackend backend;
  REQUIRE(backend.start());
  std::shared_ptr<transport::Transport> transport = transport::make_tcp();
  lb::Router router(servers_for({backend.endpoint()}), router_config("round_robin"), transport);
  auto cfg = gen_config(0, 1ms);
  cfg.out_csv = "/nonexistent/mini_prequal/output.csv";
  wg::Generator gen(cfg, router, transport);
  bool failed = false;
  try { gen.run(); } catch (const std::runtime_error&) { failed = true; }
  CHECK(failed);
}

// ---------------------------------------------------------------- end to end

TEST(end_to_end_every_policy) {
  test_support::FakeBackend b0, b1, b2;
  for (auto* b : {&b0, &b1, &b2}) {
    b->set_fixed_delay(2ms);
    REQUIRE(b->start());
  }
  auto servers = servers_for({b0.endpoint(), b1.endpoint(), b2.endpoint()});

  for (const std::string& policy : lb::policy_names()) {
    uint64_t q_before = b0.queries_received() + b1.queries_received() + b2.queries_received();
    lb::Router router(servers, router_config(policy), transport::make_tcp());
    router.start();
    wg::Generator gen(gen_config(400, 200ms), router, transport::make_tcp());
    wg::Summary s = gen.run();
    router.stop();

    std::fprintf(stderr, "    %-12s sent=%llu ok=%llu p50=%.0fus p99=%.0fus probes=%llu\n",
                 policy.c_str(), static_cast<unsigned long long>(s.sent),
                 static_cast<unsigned long long>(s.ok), s.p50_us, s.p99_us,
                 static_cast<unsigned long long>(s.probes_sent));
    check_bookkeeping(gen, s, router);
    // ~80 expected arrivals (Poisson); generous bounds.
    CHECK(s.sent >= 40 && s.sent <= 140);
    CHECK_EQ(s.ok, s.sent);
    CHECK_EQ(s.dropped, 0u);
    // Latency counts from the scheduled arrival, so it includes the 2 ms delay.
    CHECK(s.p50_us >= 2000);
    CHECK(s.p50_us <= s.p99_us);
    CHECK(s.mean_us > 0);
    CHECK(s.achieved_qps > 0);
    uint64_t q_after = b0.queries_received() + b1.queries_received() + b2.queries_received();
    CHECK_EQ(q_after - q_before, s.sent);
    if (policy == "prequal" || policy == "linear" || policy == "c3" || policy.rfind("yarp_po", 0) == 0) {
      CHECK(s.probes_sent > 0);
    } else {
      CHECK_EQ(s.probes_sent, 0u);
    }
  }
}

TEST(round_robin_spreads_load_end_to_end) {
  test_support::FakeBackend b0, b1;
  REQUIRE(b0.start());
  REQUIRE(b1.start());
  lb::Router router(servers_for({b0.endpoint(), b1.endpoint()}), router_config("round_robin"),
                    transport::make_tcp());
  router.start();
  wg::Generator gen(gen_config(400, 250ms), router, transport::make_tcp());
  wg::Summary s = gen.run();
  router.stop();
  check_bookkeeping(gen, s, router);
  int64_t diff = static_cast<int64_t>(b0.queries_received()) - static_cast<int64_t>(b1.queries_received());
  CHECK(diff >= -1 && diff <= 1);
}

TEST(arrivals_are_deterministic_for_seed) {
  test_support::FakeBackend be;
  REQUIRE(be.start());
  auto servers = servers_for({be.endpoint()});
  std::vector<wg::RequestRecord> first, second;
  for (auto* out : {&first, &second}) {
    lb::Router router(servers, router_config("random"), transport::make_tcp());
    router.start();
    wg::Generator gen(gen_config(500, 200ms, 1234), router, transport::make_tcp());
    gen.run();
    router.stop();
    *out = gen.records();
  }
  REQUIRE(first.size() == second.size());
  CHECK(first.size() > 30u);
  for (size_t i = 0; i < first.size(); ++i) {
    CHECK_EQ(first[i].scheduled_us, second[i].scheduled_us);
    CHECK_EQ(first[i].cost, second[i].cost);
  }

  // A different seed gives a different arrival pattern.
  lb::Router router(servers, router_config("random"), transport::make_tcp());
  router.start();
  wg::Generator gen(gen_config(500, 200ms, 4321), router, transport::make_tcp());
  gen.run();
  router.stop();
  bool differs = gen.records().size() != first.size();
  for (size_t i = 0; !differs && i < first.size(); ++i)
    differs = gen.records()[i].scheduled_us != first[i].scheduled_us;
  CHECK(differs);
}

TEST(ramp_schedule_shapes_arrivals) {
  test_support::FakeBackend be;
  REQUIRE(be.start());
  lb::Router router(servers_for({be.endpoint()}), router_config("random"), transport::make_tcp());
  router.start();
  wg::GeneratorConfig gc = gen_config(0, 1ms);
  gc.schedule = wg::RampSchedule::parse("200ms:50,200ms:1000");
  wg::Generator gen(gc, router, transport::make_tcp());
  wg::Summary s = gen.run();
  router.stop();
  check_bookkeeping(gen, s, router);
  uint64_t early = 0, late = 0;
  for (const auto& r : gen.records()) {
    CHECK(r.scheduled_us >= 0 && r.scheduled_us < 400000);
    (r.scheduled_us < 200000 ? early : late)++;
  }
  // Expected 10 vs 200.
  CHECK(late > early * 4);
  CHECK(late >= 120 && late <= 290);
}

TEST(backend_errors_counted_and_rif_drains) {
  test_support::FakeBackend be;
  be.set_fail_queries(true);
  REQUIRE(be.start());
  lb::Router router(servers_for({be.endpoint()}), router_config("least_loaded"),
                    transport::make_tcp());
  router.start();
  wg::Generator gen(gen_config(200, 200ms), router, transport::make_tcp());
  wg::Summary s = gen.run();
  router.stop();
  check_bookkeeping(gen, s, router);
  CHECK(s.sent > 0);
  CHECK_EQ(s.ok, 0u);
  CHECK_EQ(s.errors, s.sent);
  CHECK_NEAR(s.p99_us, 0, 0);   // no OK latencies
  CHECK(router.state().errors(0) == s.sent);
}

TEST(timeouts_counted_and_late_replies_ignored) {
  test_support::FakeBackend be;
  be.set_fixed_delay(400ms);
  REQUIRE(be.start());
  lb::Router router(servers_for({be.endpoint()}), router_config("random"), transport::make_tcp());
  router.start();
  wg::GeneratorConfig gc = gen_config(100, 150ms);
  gc.request_timeout = 100ms;
  wg::Generator gen(gc, router, transport::make_tcp());
  auto t0 = std::chrono::steady_clock::now();
  wg::Summary s = gen.run();
  auto took = std::chrono::steady_clock::now() - t0;
  router.stop();
  check_bookkeeping(gen, s, router);
  CHECK(s.sent > 0);
  CHECK_EQ(s.timeouts, s.sent);
  CHECK_EQ(s.ok, 0u);
  // Drain waits for the timeout, not for the 400 ms replies.
  CHECK(took < 2s);
  for (const auto& r : gen.records()) {
    if (r.status == wg::kStatusTimeout) CHECK(r.latency_us >= 100000 * 0.9);
  }
}

TEST(dead_server_counts_errors) {
  test_support::DeadEndpoint dead;
  REQUIRE(dead.ok());
  lb::Router router(servers_for({dead.endpoint()}), router_config("round_robin"),
                    transport::make_tcp());
  router.start();
  wg::GeneratorConfig gc = gen_config(200, 150ms);
  gc.request_timeout = 300ms;
  wg::Generator gen(gc, router, transport::make_tcp());
  auto t0 = std::chrono::steady_clock::now();
  wg::Summary s = gen.run();
  auto took = std::chrono::steady_clock::now() - t0;
  router.stop();
  check_bookkeeping(gen, s, router);
  CHECK_EQ(s.ok, 0u);
  // Requests that were dispatched fail (connection refused); none may hang.
  CHECK_EQ(s.errors + s.timeouts, s.sent);
  CHECK(took < 3s);
}

TEST(mixed_dead_and_live_servers) {
  test_support::FakeBackend live;
  REQUIRE(live.start());
  test_support::DeadEndpoint dead;
  REQUIRE(dead.ok());
  lb::Router router(servers_for({live.endpoint(), dead.endpoint()}), router_config("round_robin"),
                    transport::make_tcp());
  router.start();
  wg::GeneratorConfig gc = gen_config(300, 300ms);
  gc.request_timeout = 300ms;
  wg::Generator gen(gc, router, transport::make_tcp());
  wg::Summary s = gen.run();
  router.stop();
  check_bookkeeping(gen, s, router);
  CHECK(s.ok > 0);
  CHECK(s.errors + s.timeouts > 0);
  CHECK_EQ(live.queries_received(), s.ok);
  // Health tracking pushes traffic off the dead server after a few errors.
  CHECK(s.ok > s.errors + s.timeouts);
}

TEST(backend_closing_connections) {
  test_support::FakeBackend be;
  be.set_close_on_query(true);
  REQUIRE(be.start());
  lb::Router router(servers_for({be.endpoint()}), router_config("random"), transport::make_tcp());
  router.start();
  wg::GeneratorConfig gc = gen_config(200, 150ms);
  gc.request_timeout = 300ms;
  wg::Generator gen(gc, router, transport::make_tcp());
  wg::Summary s = gen.run();
  router.stop();
  check_bookkeeping(gen, s, router);
  CHECK(s.sent > 0);
  CHECK_EQ(s.ok, 0u);
  CHECK_EQ(s.errors + s.timeouts, s.sent);
}

TEST(outstanding_cap_drops) {
  test_support::FakeBackend be;
  be.set_fixed_delay(300ms);
  REQUIRE(be.start());
  lb::Router router(servers_for({be.endpoint()}), router_config("random"), transport::make_tcp());
  router.start();
  wg::GeneratorConfig gc = gen_config(300, 200ms);
  gc.max_outstanding_per_server = 3;
  wg::Generator gen(gc, router, transport::make_tcp());
  wg::Summary s = gen.run();
  router.stop();
  check_bookkeeping(gen, s, router);
  // ~60 arrivals within 200 ms, but at most 3 can be outstanding.
  CHECK(s.sent <= 3u);
  CHECK(s.dropped > 20u);
  CHECK_EQ(s.ok, s.sent);
  CHECK_EQ(be.queries_received(), s.sent);
}

TEST(csv_written_by_run) {
  test_support::FakeBackend be;
  REQUIRE(be.start());
  lb::Router router(servers_for({be.endpoint()}), router_config("random"), transport::make_tcp());
  router.start();
  wg::GeneratorConfig gc = gen_config(300, 150ms);
  gc.out_csv = temp_path();
  wg::Generator gen(gc, router, transport::make_tcp());
  wg::Summary s = gen.run();
  router.stop();
  std::ifstream in(gc.out_csv);
  std::string line;
  size_t n = 0;
  std::string header;
  while (std::getline(in, line)) {
    if (n == 0) header = line;
    ++n;
  }
  std::remove(gc.out_csv.c_str());
  CHECK(header.rfind("id,scheduled_us,server,cost,latency_us,status,policy,", 0) == 0);
  CHECK_EQ(n, 1 + s.sent + s.dropped);
}

TEST(request_stop_ends_early) {
  test_support::FakeBackend be;
  REQUIRE(be.start());
  lb::Router router(servers_for({be.endpoint()}), router_config("random"), transport::make_tcp());
  router.start();
  wg::Generator gen(gen_config(200, 10s), router, transport::make_tcp());
  std::thread stopper([&] {
    std::this_thread::sleep_for(150ms);
    gen.request_stop();
  });
  auto t0 = std::chrono::steady_clock::now();
  wg::Summary s = gen.run();
  auto took = std::chrono::steady_clock::now() - t0;
  stopper.join();
  router.stop();
  check_bookkeeping(gen, s, router);
  CHECK(took < 3s);
  CHECK(s.sent < 500u);
}

TEST(replies_matched_by_id_when_out_of_order) {
  // Regression guard for pipelining: with a cost-dependent delay and a wide
  // cost spread, replies on the one connection overtake each other. Each
  // record's latency must still cover *its own* delay, which only holds if
  // replies are matched by request_id rather than by position.
  test_support::FakeBackend be;
  be.set_delay_fn([](uint64_t cost) { return std::chrono::microseconds(cost); });
  REQUIRE(be.start());
  lb::Router router(servers_for({be.endpoint()}), router_config("random"), transport::make_tcp());
  router.start();
  wg::GeneratorConfig gc = gen_config(400, 300ms);
  gc.cost_mean = 8000;   // 8 ms mean delay ...
  gc.cost_sd = 6000;     // ... from ~0 to 20+ ms, so later requests often finish first
  wg::Generator gen(gc, router, transport::make_tcp());
  wg::Summary s = gen.run();
  router.stop();
  check_bookkeeping(gen, s, router);
  CHECK(s.sent > 50u);
  CHECK_EQ(s.ok, s.sent);

  const auto& recs = gen.records();
  int too_fast = 0;
  int reordered = 0;
  for (size_t i = 0; i < recs.size(); ++i) {
    if (recs[i].status != wg::kStatusOk) continue;
    if (recs[i].latency_us < static_cast<double>(recs[i].cost)) ++too_fast;
    // Reordering actually happened: a later request completed before this one.
    double done_i = static_cast<double>(recs[i].scheduled_us) + recs[i].latency_us;
    for (size_t j = i + 1; j < recs.size() && j < i + 20; ++j) {
      double done_j = static_cast<double>(recs[j].scheduled_us) + recs[j].latency_us;
      if (recs[j].status == wg::kStatusOk && done_j < done_i) { ++reordered; break; }
    }
  }
  std::fprintf(stderr, "    out-of-order completions: %d of %llu\n", reordered,
               static_cast<unsigned long long>(s.ok));
  CHECK_EQ(too_fast, 0);
  CHECK(reordered > 5);
}

TEST(achieved_qps_excludes_drain) {
  // Regression: one slow request at the end used to stretch duration_s by up
  // to request_timeout and understate achieved_qps.
  test_support::FakeBackend be;
  // Requests with a large cost take 600 ms; the run itself lasts 300 ms.
  be.set_delay_fn([](uint64_t cost) {
    return cost > 150 ? std::chrono::microseconds(600000) : std::chrono::microseconds(0);
  });
  REQUIRE(be.start());
  lb::Router router(servers_for({be.endpoint()}), router_config("random"), transport::make_tcp());
  router.start();
  wg::GeneratorConfig gc = gen_config(300, 300ms);
  gc.cost_mean = 100;
  gc.cost_sd = 30;   // a few requests exceed 150
  wg::Generator gen(gc, router, transport::make_tcp());
  wg::Summary s = gen.run();
  router.stop();
  check_bookkeeping(gen, s, router);
  std::fprintf(stderr, "    duration=%.3f wall=%.3f qps=%.1f\n", s.duration_s, s.wall_s,
               s.achieved_qps);
  CHECK_NEAR(s.duration_s, 0.3, 0.05);
  CHECK(s.wall_s > s.duration_s + 0.2);   // drain of the 600 ms requests
  CHECK_NEAR(s.achieved_qps, static_cast<double>(s.sent) / s.duration_s, 1e-9);
}

TEST(blackholed_server_does_not_stall_run) {
  // Regression: connects were blocking with no timeout, so a server that drops
  // SYNs delayed the start and kept run() from returning for ~2 minutes.
  test_support::BlackholeEndpoint hole;
  if (!hole.ok()) {
    std::fprintf(stderr, "    (accept-queue black hole not available here; skipped)\n");
    return;
  }
  test_support::FakeBackend live;
  REQUIRE(live.start());
  lb::Router router(servers_for({live.endpoint(), hole.endpoint()}), router_config("round_robin"),
                    transport::make_tcp());
  router.start();
  wg::GeneratorConfig gc = gen_config(200, 300ms);
  gc.request_timeout = 200ms;
  wg::Generator gen(gc, router, transport::make_tcp());
  auto t0 = std::chrono::steady_clock::now();
  wg::Summary s = gen.run();
  auto took = std::chrono::steady_clock::now() - t0;
  router.stop();
  check_bookkeeping(gen, s, router);
  std::fprintf(stderr, "    took %.3f s, ok=%llu errors=%llu\n",
               std::chrono::duration<double>(took).count(),
               static_cast<unsigned long long>(s.ok), static_cast<unsigned long long>(s.errors));
  // <= 1 s initial connect bound + 0.3 s schedule + drain; nowhere near minutes.
  CHECK(took < 3s);
  CHECK(s.ok > 0);
  CHECK_EQ(live.queries_received(), s.ok);
}

TEST(accept_then_close_backs_off) {
  // Regression: a peer that accepts and immediately closes used to be
  // reconnected in a tight loop (backoff reset on every EOF).
  test_support::FakeBackend be;
  be.set_close_on_query(true);
  REQUIRE(be.start());
  lb::Router router(servers_for({be.endpoint()}), router_config("random"), transport::make_tcp());
  router.start();
  wg::GeneratorConfig gc = gen_config(1000, 500ms);
  gc.request_timeout = 300ms;
  wg::Generator gen(gc, router, transport::make_tcp());
  wg::Summary s = gen.run();
  router.stop();
  check_bookkeeping(gen, s, router);
  std::fprintf(stderr, "    sent=%llu connections=%llu\n", static_cast<unsigned long long>(s.sent),
               static_cast<unsigned long long>(be.connections_accepted()));
  CHECK(s.sent > 200u);
  // Exponential backoff 50 ms .. 1 s over 0.5 s allows only a handful of
  // reconnects; without it there'd be roughly one per request.
  CHECK(be.connections_accepted() < 15u);
}

TEST(arrival_stream_independent_of_policy_seed) {
  // Regression: the thinning RNG and the policies' RNG were both seeded with
  // the raw --seed, i.e. the same mt19937_64 stream. They are now salted
  // separately; the derived streams must differ for equal seeds.
  using namespace lb::seed_stream;
  CHECK(lb::derive_seed(11, kArrivals) != lb::derive_seed(11, kPolicy));
  CHECK(lb::derive_seed(11, kCosts) != lb::derive_seed(11, kArrivals));
}

TEST(logical_clients_keep_independent_counters_and_completion_owners) {
  for (bool timeout : {false, true}) {
    test_support::FakeBackend backend;
    backend.set_fixed_delay(timeout ? 80ms : 3ms);
    REQUIRE(backend.start());
    std::shared_ptr<transport::Transport> transport = transport::make_tcp();
    auto servers = servers_for({backend.endpoint()});
    lb::Router a(servers, router_config("least_loaded"), transport);
    lb::Router b(servers, router_config("least_loaded"), transport);
    auto cfg = gen_config(300, 180ms);
    cfg.logical_client_offset = 20;
    cfg.routing_diagnostics = true;
    cfg.request_timeout = timeout ? 15ms : 1s;
    wg::Generator gen(cfg, std::vector<lb::Router*>{&a, &b}, transport);
    auto result = gen.run();
    uint64_t counts[2] = {};
    for (const auto& r : gen.records()) {
      REQUIRE(r.logical_client == 20 || r.logical_client == 21);
      ++counts[r.logical_client - 20];
      CHECK(r.selection.local_rif >= 0);
      CHECK_EQ(r.selection.minimum_ties, 1);
    }
    for (int i = 0; i < 2; ++i) {
      const auto& state = i ? b.state() : a.state();
      CHECK(counts[i] > 0);
      CHECK_EQ(state.total_rif(), 0);
      CHECK_EQ(state.successes(0) + state.errors(0), counts[i]);
    }
    CHECK_EQ(backend.connections_accepted(), 1u);
    CHECK(timeout ? result.timeouts > 0 : result.ok > 0);
  }
}

TEST(logical_client_assignment_preserves_total_arrival_and_cost_streams) {
  test_support::FakeBackend backend;
  REQUIRE(backend.start());
  std::shared_ptr<transport::Transport> transport = transport::make_tcp();
  auto servers = servers_for({backend.endpoint()});
  lb::Router a(servers, router_config("least_loaded"), transport);
  lb::Router b(servers, router_config("ll_po2c"), transport);
  auto cfg = gen_config(200, 150ms);
  wg::Generator one(cfg, a, transport);
  one.run();
  wg::Generator two(cfg, std::vector<lb::Router*>{&a, &b}, transport);
  two.run();
  REQUIRE(one.records().size() == two.records().size());
  for (size_t i = 0; i < one.records().size(); ++i) {
    CHECK_EQ(one.records()[i].scheduled_us, two.records()[i].scheduled_us);
    CHECK_EQ(one.records()[i].cost, two.records()[i].cost);
  }
}
