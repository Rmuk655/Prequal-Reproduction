// ServerState: RIF accounting, latency EWMA, counters, health/cooldown.
#include <chrono>
#include <thread>
#include <vector>

#include "clock.h"
#include "server_state.h"
#include "test_harness.h"

TEST(initial_state) {
  lb::ServerState st(3);
  CHECK_EQ(st.size(), 3u);
  for (int i = 0; i < 3; ++i) {
    CHECK_EQ(st.rif(i), 0);
    CHECK(!st.has_latency(i));
    CHECK_NEAR(st.ewma_latency_us(i), 0.0, 0);
    CHECK_EQ(st.successes(i), 0u);
    CHECK_EQ(st.errors(i), 0u);
    CHECK_EQ(st.consecutive_errors(i), 0);
    CHECK(st.is_healthy(i));
  }
  CHECK_EQ(st.total_rif(), 0);
  CHECK_NEAR(st.params().ewma_alpha, 0.2, 1e-12);
  CHECK_EQ(st.params().unhealthy_after, 3);
}

TEST(rif_send_complete_symmetric) {
  lb::ServerState st(2);
  st.on_send(0);
  st.on_send(0);
  st.on_send(1);
  CHECK_EQ(st.rif(0), 2);
  CHECK_EQ(st.rif(1), 1);
  CHECK_EQ(st.total_rif(), 3);
  st.on_complete(0, 100, true);
  st.on_complete(0, 0, false);   // errors decrement too
  st.on_complete(1, 0, false);
  CHECK_EQ(st.rif(0), 0);
  CHECK_EQ(st.rif(1), 0);
  CHECK_EQ(st.total_rif(), 0);
  CHECK_EQ(st.successes(0), 1u);
  CHECK_EQ(st.errors(0), 1u);
  CHECK_EQ(st.errors(1), 1u);
}

TEST(ewma_latency) {
  lb::ServerStateParams p;
  p.ewma_alpha = 0.5;
  lb::ServerState st(1, p);
  st.on_send(0);
  st.on_complete(0, 100, true);
  CHECK(st.has_latency(0));
  CHECK_NEAR(st.ewma_latency_us(0), 100.0, 1e-9);   // first sample seeds the average
  st.on_send(0);
  st.on_complete(0, 200, true);
  CHECK_NEAR(st.ewma_latency_us(0), 150.0, 1e-9);
  st.on_send(0);
  st.on_complete(0, 50, true);
  CHECK_NEAR(st.ewma_latency_us(0), 100.0, 1e-9);

  // Failures don't touch the average (a fast failure isn't a fast server).
  st.on_send(0);
  st.on_complete(0, 1, false);
  CHECK_NEAR(st.ewma_latency_us(0), 100.0, 1e-9);
}

TEST(ewma_default_alpha_converges) {
  lb::ServerState st(1);
  for (int i = 0; i < 200; ++i) {
    st.on_send(0);
    st.on_complete(0, 1000, true);
  }
  CHECK_NEAR(st.ewma_latency_us(0), 1000.0, 1e-6);
  for (int i = 0; i < 200; ++i) {
    st.on_send(0);
    st.on_complete(0, 3000, true);
  }
  CHECK_NEAR(st.ewma_latency_us(0), 3000.0, 1e-3);
}

TEST(unhealthy_after_consecutive_errors_and_cooldown) {
  lb::ServerStateParams p;
  p.unhealthy_after = 3;
  p.cooldown = std::chrono::milliseconds(500);
  lb::ServerState st(2, p);
  auto t0 = clock_utils::now();

  for (int i = 0; i < 2; ++i) {
    st.on_send(0);
    st.on_complete(0, 0, false, t0);
  }
  CHECK_EQ(st.consecutive_errors(0), 2);
  CHECK(st.is_healthy(0, t0));
  st.on_send(0);
  st.on_complete(0, 0, false, t0);
  CHECK(!st.is_healthy(0, t0));
  CHECK(!st.is_healthy(0, t0 + std::chrono::milliseconds(100)));
  CHECK(st.is_healthy(1, t0));   // other servers unaffected

  // Lazily re-enabled after the cooldown, with a fresh error count.
  CHECK(st.is_healthy(0, t0 + std::chrono::milliseconds(600)));
  CHECK_EQ(st.consecutive_errors(0), 0);
  CHECK_EQ(st.rif(0), 0);
  CHECK_EQ(st.errors(0), 3u);
}

TEST(success_resets_consecutive_errors) {
  lb::ServerState st(1);
  auto t = clock_utils::now();
  for (int round = 0; round < 5; ++round) {
    for (int i = 0; i < 2; ++i) {
      st.on_send(0);
      st.on_complete(0, 0, false, t);
    }
    st.on_send(0);
    st.on_complete(0, 100, true, t);
    CHECK_EQ(st.consecutive_errors(0), 0);
    CHECK(st.is_healthy(0, t));
  }
  CHECK_EQ(st.errors(0), 10u);
  CHECK_EQ(st.successes(0), 5u);
}

TEST(manual_mark_unhealthy_and_healthy) {
  lb::ServerState st(2);
  auto t = clock_utils::now();
  st.mark_unhealthy(1, t);
  CHECK(!st.is_healthy(1, t));
  st.mark_healthy(1);
  CHECK(st.is_healthy(1, t));
  st.mark_unhealthy(0, t);
  CHECK(st.is_healthy(0, t + st.params().cooldown + std::chrono::milliseconds(1)));
}

TEST(concurrent_accounting) {
  lb::ServerState st(4);
  const int threads = 8, iters = 20000;
  std::vector<std::thread> ts;
  for (int t = 0; t < threads; ++t) {
    ts.emplace_back([&st, t] {
      for (int i = 0; i < iters; ++i) {
        int s = (t + i) % 4;
        st.on_send(s);
        st.on_complete(s, 100.0 + i % 10, true);
      }
    });
  }
  for (auto& t : ts) t.join();
  CHECK_EQ(st.total_rif(), 0);
  uint64_t total = 0;
  for (int s = 0; s < 4; ++s) {
    CHECK_EQ(st.rif(s), 0);
    total += st.successes(s);
    CHECK(st.ewma_latency_us(s) >= 100.0 && st.ewma_latency_us(s) <= 109.0);
  }
  CHECK_EQ(total, static_cast<uint64_t>(threads) * iters);
}
