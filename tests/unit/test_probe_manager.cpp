// ProbeManager against in-process fake backends: probes land in the pool with
// the backend's reported load, on_query() never blocks, and dead / silent
// backends are tolerated.
#include <algorithm>
#include <chrono>
#include <cstdio>
#include <functional>
#include <memory>
#include <thread>
#include <vector>

#include "clock.h"
#include "probe_manager.h"
#include "probe_pool.h"
#include "server_state.h"
#include "support/dead_endpoint.h"
#include "support/fake_backend.h"
#include "test_harness.h"
#include "transport.h"

namespace {

  using namespace std::chrono_literals;

  // Polls `pred` every 5 ms until true or `timeout` passes.
  bool wait_until(const std::function<bool()>& pred, std::chrono::milliseconds timeout = 2000ms) {
    auto deadline = std::chrono::steady_clock::now() + timeout;
    while (std::chrono::steady_clock::now() < deadline) {
      if (pred()) return true;
      std::this_thread::sleep_for(5ms);
    }
    return pred();
  }

  std::vector<lb::ServerInfo> servers_for(const std::vector<transport::Endpoint>& eps) {
    std::vector<lb::ServerInfo> v;
    for (size_t i = 0; i < eps.size(); ++i) v.push_back({static_cast<int>(i), eps[i], 1.0});
    return v;
  }

  lb::PoolParams pool_params(size_t n) {
    lb::PoolParams p;
    p.num_servers = n;
    p.max_size = 64;                 // big enough that nothing is evicted mid-test
    p.max_age = std::chrono::seconds(10);
    return p;
  }

  lb::ProbeParams probe_params(double r_probe = 3.0) {
    lb::ProbeParams p;
    p.r_probe = r_probe;
    p.probe_timeout = 200ms;         // generous: loaded CI machines
    p.idle_probe_interval = 100ms;
    p.seed = 9;
    return p;
  }

  bool pool_has_server(lb::ProbePool& pool, int server) {
    auto snap = pool.snapshot();
    return std::any_of(snap.begin(), snap.end(), [&](const lb::Probe& p) { return p.server == server; });
  }

}

TEST(probes_arrive_with_reported_load) {
  test_support::FakeBackend b0, b1, b2;
  b0.set_probe_reply(5, 1500);
  b1.set_probe_reply(7, 2500);
  b2.set_probe_reply(0, 900);
  REQUIRE(b0.start());
  REQUIRE(b1.start());
  REQUIRE(b2.start());

  auto servers = servers_for({b0.endpoint(), b1.endpoint(), b2.endpoint()});
  lb::ProbePool pool(pool_params(3));
  lb::ProbeManager pm(servers, transport::make_tcp(), pool, probe_params(3.0));
  pm.start();
  CHECK(pm.running());

  // r_probe = 3 with 3 servers: every query probes all of them.
  for (int i = 0; i < 5; ++i) {
    pm.on_query();
    std::this_thread::sleep_for(2ms);
  }
  CHECK(wait_until([&] {
    return pool_has_server(pool, 0) && pool_has_server(pool, 1) && pool_has_server(pool, 2);
  }));

  for (const lb::Probe& p : pool.snapshot()) {
    REQUIRE(p.server >= 0 && p.server < 3);
    if (p.server == 0) {
      CHECK_EQ(p.rif, 5u);
      CHECK_NEAR(p.latency_us, 1500, 1e-9);
    } else if (p.server == 1) {
      CHECK_EQ(p.rif, 7u);
      CHECK_NEAR(p.latency_us, 2500, 1e-9);
    } else {
      CHECK_EQ(p.rif, 0u);
      CHECK_NEAR(p.latency_us, 900, 1e-9);
    }
    CHECK_EQ(p.uses, 0);
    CHECK(p.received <= clock_utils::now());
  }

  CHECK(pm.probes_received() > 0);
  CHECK(pm.probes_sent() >= pm.probes_received());
  CHECK(b0.probes_received() > 0);
  CHECK(b1.probes_received() > 0);
  CHECK(b2.probes_received() > 0);
  lb::ProbeStats st = pm.stats();
  CHECK_EQ(st.sent, pm.probes_sent());
  CHECK_EQ(st.received, pm.probes_received());

  pm.stop();
  CHECK(!pm.running());
  pm.stop();   // idempotent
}

TEST(probe_connections_are_persistent) {
  test_support::FakeBackend be;
  REQUIRE(be.start());
  auto servers = servers_for({be.endpoint()});
  lb::ProbePool pool(pool_params(1));
  lb::ProbeManager pm(servers, transport::make_tcp(), pool, probe_params(1.0));
  pm.start();
  for (int i = 0; i < 30; ++i) {
    pm.on_query();
    std::this_thread::sleep_for(1ms);
  }
  CHECK(wait_until([&] { return pm.probes_received() >= 20; }));
  pm.stop();
  // Connections are reused across probes, not opened per probe.
  CHECK(be.connections_accepted() < 10u);
  CHECK(be.probes_received() >= 20u);
}

TEST(probe_rate_tracks_r_probe) {
  test_support::FakeBackend b0, b1, b2, b3;
  for (auto* b : {&b0, &b1, &b2, &b3}) REQUIRE(b->start());
  auto servers = servers_for({b0.endpoint(), b1.endpoint(), b2.endpoint(), b3.endpoint()});
  lb::ProbePool pool(pool_params(4));
  lb::ProbeParams pp = probe_params(1.5);
  pp.idle_probe_interval = 10s;    // keep idle probes out of the count
  lb::ProbeManager pm(servers, transport::make_tcp(), pool, pp);
  pm.start();
  const int queries = 60;
  for (int i = 0; i < queries; ++i) {
    pm.on_query();
    std::this_thread::sleep_for(1ms);
  }
  // Fractional accumulator: exactly 1.5 per query on average -> 90 probes.
  CHECK(wait_until([&] { return pm.probes_received() + pm.probes_failed() >= 85; }));
  std::this_thread::sleep_for(50ms);
  uint64_t sent = pm.probes_sent();
  std::fprintf(stderr, "    probes sent for %d queries at r_probe 1.5: %llu\n", queries,
               static_cast<unsigned long long>(sent));
  CHECK(sent >= 85 && sent <= 95);
  CHECK_EQ(pm.probes_failed(), 0u);
  uint64_t at_backends = b0.probes_received() + b1.probes_received() + b2.probes_received() +
                         b3.probes_received();
  CHECK_EQ(at_backends, sent);
  // Targets are uniform: every backend got some.
  for (auto* b : {&b0, &b1, &b2, &b3}) CHECK(b->probes_received() >= 8);
  pm.stop();
}

TEST(on_query_never_blocks) {
  // Probes to these never complete: one backend swallows probes, one is dead.
  test_support::FakeBackend silent;
  silent.set_ignore_probes(true);
  REQUIRE(silent.start());
  test_support::DeadEndpoint dead;
  REQUIRE(dead.ok());
  auto servers = servers_for({silent.endpoint(), dead.endpoint()});
  lb::ProbePool pool(pool_params(2));
  lb::ProbeParams pp = probe_params(2.0);
  pp.probe_timeout = 300ms;
  lb::ProbeManager pm(servers, transport::make_tcp(), pool, pp);

  // Before start(): must not block either.
  auto t0 = std::chrono::steady_clock::now();
  for (int i = 0; i < 1000; ++i) pm.on_query();
  auto before_start = std::chrono::steady_clock::now() - t0;
  CHECK(before_start < 100ms);

  pm.start();
  t0 = std::chrono::steady_clock::now();
  for (int i = 0; i < 2000; ++i) pm.on_query();
  auto elapsed = std::chrono::steady_clock::now() - t0;
  // 4000 probes that each take up to 300 ms: anything synchronous would take minutes.
  CHECK(elapsed < 200ms);

  auto stop_t0 = std::chrono::steady_clock::now();
  pm.stop();
  // stop() must not wait for the whole backlog of hopeless probes.
  CHECK(std::chrono::steady_clock::now() - stop_t0 < 3s);
  CHECK_EQ(pool.size(), 0u);
}

TEST(dead_backend_tolerated) {
  test_support::FakeBackend live;
  live.set_probe_reply(2, 1000);
  REQUIRE(live.start());
  test_support::DeadEndpoint dead;
  REQUIRE(dead.ok());
  auto servers = servers_for({dead.endpoint(), live.endpoint()});
  lb::ProbePool pool(pool_params(2));
  lb::ProbeManager pm(servers, transport::make_tcp(), pool, probe_params(2.0));
  pm.start();
  for (int i = 0; i < 20; ++i) {
    pm.on_query();
    std::this_thread::sleep_for(2ms);
  }
  CHECK(wait_until([&] { return pm.probes_failed() > 0 && pool_has_server(pool, 1); }));
  CHECK(!pool_has_server(pool, 0));
  for (const lb::Probe& p : pool.snapshot()) {
    CHECK_EQ(p.server, 1);
    CHECK_EQ(p.rif, 2u);
  }
  pm.stop();
}

TEST(silent_backend_times_out) {
  test_support::FakeBackend silent, live;
  silent.set_ignore_probes(true);
  REQUIRE(silent.start());
  REQUIRE(live.start());
  auto servers = servers_for({silent.endpoint(), live.endpoint()});
  lb::ProbePool pool(pool_params(2));
  lb::ProbeParams pp = probe_params(2.0);
  pp.probe_timeout = 30ms;
  lb::ProbeManager pm(servers, transport::make_tcp(), pool, pp);
  pm.start();
  for (int i = 0; i < 10; ++i) {
    pm.on_query();
    std::this_thread::sleep_for(5ms);
  }
  CHECK(wait_until([&] { return pm.probes_failed() >= 2 && pool_has_server(pool, 1); }));
  CHECK(silent.probes_received() > 0);   // probes were sent, just never answered
  CHECK(!pool_has_server(pool, 0));
  // A timeout fails only that probe: the connection itself is kept.
  std::this_thread::sleep_for(100ms);
  CHECK_EQ(silent.connections_accepted(), 1u);
  pm.stop();
}

TEST(late_reply_dropped_connection_kept) {
  // Regression: one slow reply used to tear down the connection and fail every
  // pipelined probe on it. Now only expired probes fail; their late replies
  // are ignored (ids are unique) and the connection keeps working.
  test_support::FakeBackend be;
  be.set_probe_reply(6, 600);
  be.set_probe_delay(std::chrono::milliseconds(80));
  REQUIRE(be.start());
  auto servers = servers_for({be.endpoint()});
  lb::ProbePool pool(pool_params(1));
  lb::ProbeParams pp = probe_params(1.0);
  pp.probe_timeout = 30ms;
  pp.idle_probe_interval = 10s;
  lb::ProbeManager pm(servers, transport::make_tcp(), pool, pp);
  pm.start();
  for (int i = 0; i < 5; ++i) {
    pm.on_query();
    std::this_thread::sleep_for(5ms);
  }
  // All five time out, and their replies arrive late (after ~80 ms).
  CHECK(wait_until([&] { return pm.probes_failed() >= 5; }));
  std::this_thread::sleep_for(150ms);
  CHECK_EQ(pm.probes_failed(), 5u);       // counted once each, not per reset
  CHECK_EQ(pm.probes_received(), 0u);     // late replies not folded into the pool
  CHECK_EQ(pool.size(), 0u);
  CHECK_EQ(be.connections_accepted(), 1u);

  // Same connection, now fast: probes succeed again.
  be.set_probe_delay(std::chrono::microseconds(0));
  CHECK(wait_until([&] {
    pm.on_query();
    std::this_thread::sleep_for(2ms);
    return pm.probes_received() >= 3;
  }));
  CHECK_EQ(be.connections_accepted(), 1u);
  CHECK_EQ(pm.probes_failed(), 5u);
  pm.stop();
}

TEST(mixed_fast_and_late_replies_on_one_connection) {
  // Probes pipelined on one connection: those that time out fail individually,
  // and the connection stays up for the next ones.
  test_support::FakeBackend be;
  be.set_probe_reply(1, 100);
  REQUIRE(be.start());
  auto servers = servers_for({be.endpoint()});
  lb::ProbePool pool(pool_params(1));
  lb::ProbeParams pp = probe_params(1.0);
  pp.probe_timeout = 40ms;
  pp.idle_probe_interval = 10s;
  lb::ProbeManager pm(servers, transport::make_tcp(), pool, pp);
  pm.start();
  pm.on_query();
  CHECK(wait_until([&] { return pm.probes_received() == 1; }));
  be.set_probe_delay(std::chrono::milliseconds(100));
  pm.on_query();
  pm.on_query();
  CHECK(wait_until([&] { return pm.probes_failed() == 2; }));
  be.set_probe_delay(std::chrono::microseconds(0));
  std::this_thread::sleep_for(120ms);   // the two late replies arrive and are dropped
  pm.on_query();
  CHECK(wait_until([&] { return pm.probes_received() == 2; }));
  CHECK_EQ(pm.probes_failed(), 2u);
  CHECK_EQ(be.connections_accepted(), 1u);
  pm.stop();
}

TEST(stop_not_blocked_by_blackholed_connect) {
  // Regression: connects used to be plain blocking connect()s, so a host that
  // drops SYNs wedged the worker (~2 min) and stop() hung in join().
  test_support::BlackholeEndpoint hole;
  if (!hole.ok()) {
    std::fprintf(stderr, "    (accept-queue black hole not available here; skipped)\n");
    return;
  }
  test_support::FakeBackend live;
  live.set_probe_reply(1, 100);
  REQUIRE(live.start());
  // One worker per server for n <= 4, so put both on worker 0 with n = 5:
  // servers 0 and 4 share it.
  test_support::DeadEndpoint d1, d2, d3;
  auto servers = servers_for({hole.endpoint(), d1.endpoint(), d2.endpoint(), d3.endpoint(),
                              live.endpoint()});
  lb::ProbePool pool(pool_params(5));
  lb::ProbeParams pp = probe_params(5.0);   // every query probes every server
  pp.probe_timeout = 100ms;
  pp.idle_probe_interval = 10s;
  lb::ProbeManager pm(servers, transport::make_tcp(), pool, pp);
  pm.start();
  // The live server sharing the black hole's worker still gets probed.
  CHECK(wait_until([&] {
    pm.on_query();
    std::this_thread::sleep_for(10ms);
    return pool_has_server(pool, 4);
  }, 3000ms));
  pm.on_query();
  std::this_thread::sleep_for(20ms);   // likely inside a connect to the black hole now
  auto t0 = std::chrono::steady_clock::now();
  pm.stop();
  CHECK(std::chrono::steady_clock::now() - t0 < 1s);
}

TEST(idle_probing_without_queries) {
  test_support::FakeBackend b0, b1;
  b0.set_probe_reply(1, 100);
  b1.set_probe_reply(1, 100);
  REQUIRE(b0.start());
  REQUIRE(b1.start());
  auto servers = servers_for({b0.endpoint(), b1.endpoint()});
  lb::ProbePool pool(pool_params(2));
  lb::ProbeParams pp = probe_params(3.0);
  pp.idle_probe_interval = 30ms;
  lb::ProbeManager pm(servers, transport::make_tcp(), pool, pp);
  pm.start();
  // No on_query() at all: the idle timer alone must keep probing.
  CHECK(wait_until([&] { return pm.probes_received() >= 3; }, 2000ms));
  CHECK(pool.size() >= 1u);
  // At roughly one probe per interval, not a flood.
  std::this_thread::sleep_for(300ms);
  CHECK(pm.probes_sent() < 40u);
  pm.stop();
}

TEST(reconnects_after_backend_drops_connections) {
  test_support::FakeBackend be;
  be.set_probe_reply(4, 400);
  REQUIRE(be.start());
  auto servers = servers_for({be.endpoint()});
  lb::ProbePool pool(pool_params(1));
  lb::ProbeManager pm(servers, transport::make_tcp(), pool, probe_params(1.0));
  pm.start();
  pm.on_query();
  CHECK(wait_until([&] { return pm.probes_received() >= 1; }));

  be.close_all_connections();
  std::this_thread::sleep_for(20ms);
  uint64_t before = pm.probes_received();
  // Some probes may fail on the dead connection; later ones must succeed.
  CHECK(wait_until([&] {
    pm.on_query();
    return pm.probes_received() > before + 2;
  }, 3000ms));
  CHECK(be.connections_accepted() >= 2u);
  pm.stop();
}

TEST(destructor_stops_running_manager) {
  test_support::FakeBackend be;
  REQUIRE(be.start());
  auto servers = servers_for({be.endpoint()});
  lb::ProbePool pool(pool_params(1));
  {
    lb::ProbeManager pm(servers, transport::make_tcp(), pool, probe_params(1.0));
    pm.start();
    pm.start();   // idempotent
    for (int i = 0; i < 10; ++i) pm.on_query();
    CHECK(wait_until([&] { return be.open_connections() >= 1u; }));
    // Leaving scope without stop(): the destructor must join cleanly.
  }
  // Workers really stopped: no more (idle) probes, and the connection is closed.
  CHECK(wait_until([&] { return be.open_connections() == 0u; }));
  size_t pool_after = pool.size();
  uint64_t probes_after = be.probes_received();
  std::this_thread::sleep_for(250ms);   // > 2 idle intervals (100 ms)
  CHECK_EQ(pool.size(), pool_after);
  CHECK_EQ(be.probes_received(), probes_after);
}
