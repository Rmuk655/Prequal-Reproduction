#pragma once
#include <atomic>
#include <chrono>
#include <cstdint>
#include <memory>
#include <mutex>
#include <random>
#include <string>
#include <vector>

#include "clock.h"
#include "policy.h"
#include "probe_manager.h"
#include "probe_pool.h"
#include "server_state.h"

/*
 * Concrete selection policies. Normally built through make_policy(); declared
 * here so tests can poke at policy-specific state (e.g. WRR weights).
 *
 * All of them skip unhealthy servers via healthy_indices() (fail-open), are
 * safe for concurrent select() callers, and draw randomness from a
 * mutex-guarded std::mt19937_64 seeded from derive_seed(PolicyDeps::seed, ...),
 * so runs are reproducible for a given seed (up to thread interleaving) while
 * staying independent of the generator's arrival stream for the same seed.
 *
 * One .cpp per policy under load_balancer/src/policies/; the factory is in
 * load_balancer/src/policies/factory.cpp.
 */

namespace lb {

  // Uniform over healthy servers.
  class RandomPolicy : public Policy {
   public:
    explicit RandomPolicy(const PolicyDeps& deps);
    int select() override;
    std::string name() const override { return "random"; }

   private:
    const std::vector<ServerInfo>* servers_;
    ServerState* state_;
    std::mutex mu_;
    std::mt19937_64 rng_;
  };

  // Atomic counter mod n; advances past unhealthy servers (at most n steps).
  class RoundRobinPolicy : public Policy {
   public:
    explicit RoundRobinPolicy(const PolicyDeps& deps);
    int select() override;
    std::string name() const override { return "round_robin"; }

   private:
    const std::vector<ServerInfo>* servers_;
    ServerState* state_;
    std::atomic<uint64_t> next_{0};
  };

  // Smooth weighted round robin (nginx): each pick adds weight_i to current_i
  // for every healthy i, picks the max current_i, then subtracts the healthy
  // total from it. Weights start from ServerInfo::weight. In dynamic mode they
  // are recomputed at most every recompute_interval (lazily, inside select())
  // as success_rate / ewma_latency_us from ServerState - a client-side proxy
  // for Google WRR's qps/cpu - falling back to the static weight for servers
  // with no latency data yet. success_rate is windowed: the share of OK
  // completions since the previous recompute, so a server that starts failing
  // late in a run loses weight within one interval (lifetime counters would
  // barely move after many earlier successes). A window with no completions
  // moves the rate halfway back towards 1, so a server WRR has shed is
  // retried rather than starved forever. Non-positive weights are treated as
  // tiny, not zero.
  class WrrPolicy : public Policy {
   public:
    explicit WrrPolicy(const PolicyDeps& deps,
                       clock_utils::Duration recompute_interval = std::chrono::milliseconds(500));
    int select() override;
    std::string name() const override { return "wrr"; }

    bool dynamic() const { return dynamic_; }
    std::vector<double> weights() const;   // current effective weights (copy)
    // Forces a dynamic recompute now (no-op in static mode). Exposed for tests.
    void recompute_weights(clock_utils::TimePoint now = clock_utils::now());

   private:
    void recompute_locked(clock_utils::TimePoint now);

    const std::vector<ServerInfo>* servers_;
    ServerState* state_;
    bool dynamic_;
    clock_utils::Duration interval_;
    mutable std::mutex mu_;
    std::vector<double> static_weights_;
    std::vector<double> weights_;
    std::vector<double> current_;
    std::vector<uint64_t> prev_ok_;    // ServerState counters at the last recompute
    std::vector<uint64_t> prev_err_;
    std::vector<double> rate_;         // windowed success rate per server
    clock_utils::TimePoint last_recompute_;
  };

  // Lowest client-local RIF among healthy servers; random tie-break.
  class LeastLoadedPolicy : public Policy {
   public:
    explicit LeastLoadedPolicy(const PolicyDeps& deps);
    int select() override;
    std::string name() const override { return "least_loaded"; }

   private:
    const std::vector<ServerInfo>* servers_;
    ServerState* state_;
    std::mutex mu_;
    std::mt19937_64 rng_;
  };

  // Power of two choices: two distinct random healthy servers, lower
  // client-local RIF wins, random tie-break. One healthy server -> that one.
  class LlPo2cPolicy : public Policy {
   public:
    explicit LlPo2cPolicy(const PolicyDeps& deps);
    int select() override;
    std::string name() const override { return "ll_po2c"; }

   private:
    const std::vector<ServerInfo>* servers_;
    ServerState* state_;
    std::mutex mu_;
    std::mt19937_64 rng_;
  };

  // Prequal (async mode). select():
  //   1. probe_manager.on_query()   (non-blocking; schedules r_probe probes)
  //   2. pool.select(now, healthy)   (HCL over probes of client-side healthy
  //                                  servers), or uniform random over healthy
  //                                  servers if fewer than min_select_size
  //                                  such probes remain
  //   3. pool.remove_per_query(now)
  // start()/stop() forward to the probe manager.
  class PrequalPolicy : public Policy {
   public:
    explicit PrequalPolicy(const PolicyDeps& deps);
    ~PrequalPolicy() override;

    int select() override;
    std::string name() const override { return "prequal"; }
    void start() override;
    void stop() override;
    ProbeStats probe_stats() const override;

    ProbePool& pool() { return pool_; }
    ProbeManager& probe_manager() { return *manager_; }
    // Selections served by the uniform-random fallback (pool empty/too small).
    uint64_t fallback_count() const { return fallbacks_.load(); }

   private:
    const std::vector<ServerInfo>* servers_;
    ServerState* state_;
    ProbePool pool_;                         // declared before manager_: manager holds a ref
    std::unique_ptr<ProbeManager> manager_;
    std::mutex mu_;
    std::mt19937_64 rng_;
    std::atomic<uint64_t> fallbacks_{0};
  };

}
