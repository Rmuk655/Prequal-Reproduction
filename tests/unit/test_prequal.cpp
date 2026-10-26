// Prequal end to end against fake backends: it steers away from replicas that
// report high RIF or latency, and falls back to random when it can't probe.
#include <chrono>
#include <functional>
#include <memory>
#include <string>
#include <thread>
#include <vector>

#include "policies.h"
#include "router.h"
#include "support/dead_endpoint.h"
#include "support/fake_backend.h"
#include "test_harness.h"
#include "transport.h"

namespace {

  using namespace std::chrono_literals;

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

  lb::RouterConfig prequal_config() {
    lb::RouterConfig cfg;
    cfg.policy = "prequal";
    cfg.probe.probe_timeout = 200ms;
    cfg.probe.idle_probe_interval = 50ms;
    cfg.seed = 3;
    cfg.probe.seed = 3;
    return cfg;
  }

  // Warm the pool, then route `n` queries spaced 1 ms apart (so probe replies
  // keep flowing in) and return per-server pick counts. Each routed query is
  // completed immediately, so client-local RIF stays 0.
  std::vector<int> route_counts(lb::Router& r, int n) {
    auto& pq = dynamic_cast<lb::PrequalPolicy&>(r.policy());
    for (int i = 0; i < 20 && pq.pool().size() < 3; ++i) {
      int s = r.route();
      r.on_send(s);
      r.on_complete(s, 1000, true);
      std::this_thread::sleep_for(5ms);
    }
    std::vector<int> c(r.servers().size(), 0);
    for (int i = 0; i < n; ++i) {
      int s = r.route();
      if (s < 0 || s >= static_cast<int>(c.size())) return {};
      ++c[s];
      r.on_send(s);
      r.on_complete(s, 1000, true);
      std::this_thread::sleep_for(1ms);
    }
    return c;
  }

}

TEST(prequal_avoids_high_rif_and_latency) {
  test_support::FakeBackend hot, a, b;
  hot.set_probe_reply(100, 50000);
  a.set_probe_reply(1, 1000);
  b.set_probe_reply(1, 1200);
  REQUIRE(hot.start());
  REQUIRE(a.start());
  REQUIRE(b.start());

  lb::Router r(servers_for({hot.endpoint(), a.endpoint(), b.endpoint()}), prequal_config(),
               transport::make_tcp());
  r.start();
  CHECK_EQ(r.policy_name(), std::string("prequal"));
  std::vector<int> c = route_counts(r, 300);
  REQUIRE(c.size() == 3u);
  std::fprintf(stderr, "    picks: hot=%d a=%d b=%d\n", c[0], c[1], c[2]);
  // Random would send ~100 to the hot replica; only fallbacks may land there.
  CHECK(c[0] < 30);
  CHECK(c[1] + c[2] > 270);
  CHECK(r.probe_stats().sent > 0);
  CHECK(r.probe_stats().received > 0);
  r.stop();
}

TEST(prequal_rif_control_with_equal_latency) {
  test_support::FakeBackend busy, idle1, idle2;
  busy.set_probe_reply(40, 1000);
  idle1.set_probe_reply(0, 1000);
  idle2.set_probe_reply(0, 1000);
  REQUIRE(busy.start());
  REQUIRE(idle1.start());
  REQUIRE(idle2.start());

  lb::Router r(servers_for({busy.endpoint(), idle1.endpoint(), idle2.endpoint()}),
               prequal_config(), transport::make_tcp());
  r.start();
  std::vector<int> c = route_counts(r, 300);
  REQUIRE(c.size() == 3u);
  std::fprintf(stderr, "    picks: busy=%d idle1=%d idle2=%d\n", c[0], c[1], c[2]);
  CHECK(c[0] < 30);
  CHECK(c[1] > 30 && c[2] > 30);   // load still spreads across the good replicas
  r.stop();
}

TEST(prequal_latency_control_with_equal_rif) {
  test_support::FakeBackend slow, fast, mid;
  slow.set_probe_reply(2, 90000);
  fast.set_probe_reply(2, 500);
  mid.set_probe_reply(2, 20000);
  REQUIRE(slow.start());
  REQUIRE(fast.start());
  REQUIRE(mid.start());

  lb::RouterConfig cfg = prequal_config();
  lb::Router r(servers_for({slow.endpoint(), fast.endpoint(), mid.endpoint()}), cfg,
               transport::make_tcp());
  r.start();
  std::vector<int> c = route_counts(r, 300);
  REQUIRE(c.size() == 3u);
  std::fprintf(stderr, "    picks: slow=%d fast=%d mid=%d\n", c[0], c[1], c[2]);
  CHECK(c[1] > c[2]);
  CHECK(c[1] > c[0]);
  CHECK(c[0] < 40);
  r.stop();
}

TEST(prequal_adapts_when_load_shifts) {
  test_support::FakeBackend x, y;
  x.set_probe_reply(0, 500);
  y.set_probe_reply(50, 40000);
  REQUIRE(x.start());
  REQUIRE(y.start());

  lb::RouterConfig cfg = prequal_config();
  cfg.pool.max_age = 200ms;   // so old probes about x don't linger after the shift
  lb::Router r(servers_for({x.endpoint(), y.endpoint()}), cfg, transport::make_tcp());
  r.start();
  std::vector<int> c = route_counts(r, 150);
  REQUIRE(c.size() == 2u);
  CHECK(c[0] > c[1] * 3);

  x.set_probe_reply(50, 40000);
  y.set_probe_reply(0, 500);
  std::this_thread::sleep_for(250ms);   // let the old probes expire
  c = route_counts(r, 150);
  REQUIRE(c.size() == 2u);
  std::fprintf(stderr, "    after shift: x=%d y=%d\n", c[0], c[1]);
  CHECK(c[1] > c[0] * 3);
  r.stop();
}

TEST(prequal_falls_back_when_nothing_answers) {
  test_support::DeadEndpoint d0, d1, d2;
  REQUIRE(d0.ok() && d1.ok() && d2.ok());
  auto servers = servers_for({d0.endpoint(), d1.endpoint(), d2.endpoint()});
  lb::Router r(servers, prequal_config(), transport::make_tcp());
  r.start();
  auto& pq = dynamic_cast<lb::PrequalPolicy&>(r.policy());
  std::vector<int> c(3, 0);
  for (int i = 0; i < 300; ++i) {
    int s = r.route();
    REQUIRE(s >= 0 && s < 3);
    ++c[s];
  }
  CHECK_EQ(pq.fallback_count(), 300u);
  for (int v : c) CHECK(v > 50);   // uniform fallback
  CHECK(wait_until([&] { return r.probe_stats().failed > 0; }));
  CHECK_EQ(r.probe_stats().received, 0u);
  r.stop();
}

TEST(prequal_routes_from_pool_when_it_has_probes) {
  test_support::FakeBackend be0, be1;
  be0.set_probe_reply(0, 100);
  be1.set_probe_reply(0, 100);
  REQUIRE(be0.start());
  REQUIRE(be1.start());
  lb::Router r(servers_for({be0.endpoint(), be1.endpoint()}), prequal_config(),
               transport::make_tcp());
  r.start();
  auto& pq = dynamic_cast<lb::PrequalPolicy&>(r.policy());
  // Idle probes fill it; the default min_select_size is 2 (paper §4).
  CHECK(wait_until([&] { return pq.pool().size() >= 2; }));
  uint64_t fb_before = pq.fallback_count();
  int s = r.route();
  CHECK(s >= 0 && s < 2);
  CHECK_EQ(pq.fallback_count(), fb_before);
  r.stop();
}

TEST(prequal_skips_client_side_unhealthy_server) {
  // A fast-failing sinkhole: server 0 advertises the most attractive load
  // (RIF 0, 100 us) but fails queries. Once ServerState marks it unhealthy,
  // Prequal must route by HCL among the *other* probes - not drop to random
  // and not consume server 0's probe - and send it nothing.
  test_support::FakeBackend sink, good, worse;
  sink.set_probe_reply(0, 100);
  good.set_probe_reply(1, 1000);
  worse.set_probe_reply(1, 30000);
  REQUIRE(sink.start());
  REQUIRE(good.start());
  REQUIRE(worse.start());
  lb::RouterConfig cfg = prequal_config();
  cfg.cooldown = std::chrono::seconds(30);   // stays unhealthy for the whole test
  lb::Router r(servers_for({sink.endpoint(), good.endpoint(), worse.endpoint()}), cfg,
               transport::make_tcp());
  r.start();
  auto& pq = dynamic_cast<lb::PrequalPolicy&>(r.policy());
  // Three consecutive errors trip the health check (unhealthy_after = 3).
  for (int i = 0; i < 3; ++i) {
    r.on_send(0);
    r.on_complete(0, 50, false);
  }
  REQUIRE(!r.state().is_healthy(0));

  CHECK(wait_until([&] { return pq.pool().size() >= 3; }));
  uint64_t fb_before = pq.fallback_count();
  std::vector<int> c = route_counts(r, 200);
  REQUIRE(c.size() == 3u);
  std::fprintf(stderr, "    picks: sink=%d good=%d worse=%d fallbacks=%llu\n", c[0], c[1], c[2],
               static_cast<unsigned long long>(pq.fallback_count() - fb_before));
  CHECK_EQ(c[0], 0);
  CHECK(c[1] > c[2]);                                // HCL still steers among healthy ones
  CHECK(pq.fallback_count() - fb_before < 40u);      // not quietly random routing
  r.stop();
}
