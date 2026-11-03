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
#include "policy_poller.h"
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

  // Smooth WRR with asynchronous backend telemetry. Weight = successful QPS /
  // (worker CPU fraction / nominal allocation), normalized to static units.
  // No valid interval yet, reset counters, zero CPU or >2s stale: static fallback.
  // Optional latency mode retains the previous success-fraction/latency proxy.
  class WrrPolicy : public Policy {
   public:
    explicit WrrPolicy(const PolicyDeps& deps,
                       clock_utils::Duration recompute_interval = std::chrono::milliseconds(500));
    ~WrrPolicy() override;
    int select() override;
    int select_observed(SelectionInfo* info) override;
    std::string name() const override { return "wrr"; }

    bool dynamic() const { return dynamic_; }
    std::vector<double> weights() const;   // current effective weights (copy)
    // Forces a dynamic recompute now (no-op in static mode). Exposed for tests.
    void recompute_weights(clock_utils::TimePoint now = clock_utils::now());
    void on_telemetry(int server, const wire::TelemetryResp& sample,
                      clock_utils::TimePoint now = clock_utils::now());
    void on_rate(double qps) override;
    void start() override;
    void stop() override;
    // Telemetry requests are not PROBE frames and must not enter probes/query.
    ProbeStats telemetry_stats() const override;

   private:
    void recompute_locked(clock_utils::TimePoint now);
    void recompute_latency_locked();

    const std::vector<ServerInfo>* servers_;
    ServerState* state_;
    bool dynamic_;
    std::string weight_mode_;
    clock_utils::Duration interval_;
    clock_utils::Duration telemetry_max_age_ = std::chrono::seconds(2);
    double report_ms_, probes_per_query_, control_time_scale_;
    clock_utils::Duration idle_interval_;
    mutable std::mutex mu_;
    std::vector<double> static_weights_;
    std::vector<double> weights_;
    std::vector<double> current_;
    std::vector<clock_utils::TimePoint> weight_reports_;
    struct Sample {
      wire::TelemetryResp previous;
      bool baseline = false;
      bool valid_weight = false;
      double raw_weight = 0;
      clock_utils::TimePoint received{};
    };
    std::vector<Sample> samples_;
    std::vector<uint64_t> prev_ok_, prev_err_;
    std::vector<double> success_rate_;
    std::unique_ptr<PolicyPoller> poller_;
    clock_utils::TimePoint last_recompute_;
  };

  // Lowest client-local RIF; historical bidirectional, forward-cyclic, or
  // uniform-random ties. Only forward-cyclic seeds the initial ring position.
  class LeastLoadedPolicy : public Policy {
   public:
    explicit LeastLoadedPolicy(const PolicyDeps& deps, std::string mode = "least_loaded");
    int select() override;
    int select_observed(SelectionInfo* info) override;
    std::string name() const override { return mode_; }

   private:
    const std::vector<ServerInfo>* servers_;
    ServerState* state_;
    std::mutex mu_;
    int last_ = -1;
    std::string mode_;
    std::mt19937_64 rng_;
  };

  // Sample distinct healthy servers and minimize client-local RIF with random
  // ties. Defaults to the historical power-of-two implementation and RNG stream.
  class LlPo2cPolicy : public Policy {
   public:
    explicit LlPo2cPolicy(const PolicyDeps& deps, size_t candidates = 2);
    int select() override;
    int select_observed(SelectionInfo* info) override;
    std::string name() const override { return "ll_po" + std::to_string(candidates_) + "c"; }

   private:
    const std::vector<ServerInfo>* servers_;
    ServerState* state_;
    size_t candidates_;
    std::mutex mu_;
    std::mt19937_64 rng_;
  };

  // Poll all servers for total server RIF. Use a fixed interval or match the
  // estimated Prequal budget at this client's offered QPS. Picks never do I/O.
  // Missing or older-than-2s samples fall back to a uniform healthy choice.
  class YarpPo2cPolicy : public Policy {
   public:
    explicit YarpPo2cPolicy(const PolicyDeps& deps, size_t candidates = 2);
    ~YarpPo2cPolicy() override;
    int select() override;
    int select_observed(SelectionInfo* info) override;
    std::string name() const override { return "yarp_po" + std::to_string(candidates_) + "c"; }
    void start() override;
    void stop() override;
    ProbeStats probe_stats() const override;
    void on_probe(int server, uint32_t rif,
                  clock_utils::TimePoint now = clock_utils::now(),
                  clock_utils::TimePoint request_started = {});
    void on_rate(double qps) override;

   private:
    const std::vector<ServerInfo>* servers_;
    ServerState* state_;
    size_t candidates_;
    struct Sample {
      uint32_t rif = 0;
      clock_utils::TimePoint received{};
      clock_utils::TimePoint request_started{};
      bool valid = false;
    };
    std::mutex mu_;
    std::mt19937_64 rng_;
    std::vector<Sample> samples_;
    std::unique_ptr<PolicyPoller> poller_;
    double poll_ms_;
    double probes_per_query_;
    double idle_seconds_;
    clock_utils::Duration max_cache_age_;
  };

  // Shared pool policy: Prequal uses HCL, linear minimizes
  // (1-lambda)*latency_us + lambda*alpha_us*RIF (default lambda=.5).
  // C3 minimizes (R-service)+qhat^3*service,
  // where qhat=1+client_RIF*num_clients+fresh_probe_queue_EWMA.
  // select() only recommends a healthy pooled server,
  // or random fallback. on_send() accounts reuse/RIF, schedules query-driven
  // probes and removes stale/worst entries. Dropped queries do none of these.
  // start()/stop() forward to the probe manager.
  class PrequalPolicy : public Policy {
   public:
    explicit PrequalPolicy(const PolicyDeps& deps, std::string mode = "prequal");
    ~PrequalPolicy() override;

    int select() override;
    int select_observed(SelectionInfo* info) override;
    std::string name() const override { return mode_; }
    void on_response(int server, double rpc_us, double server_us, double service_us) override;
    void on_send(int server) override;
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
    // C3 estimates belong to this client. Only fresh probes update queue EWMA;
    // repeated selection of a cached entry must not smooth the same sample.
    struct Estimate {
      double queue = 0;
      double rpc = 0;
      double service = 0;
      bool has_queue = false;
      bool has_response = false;
    };
    std::string mode_;
    double alpha_us_;
    double lambda_;
    int num_clients_;
    double beta_;
    std::mutex estimates_mu_;
    std::vector<Estimate> estimates_;
    void fresh_probe(const Probe& probe);
    double score(const Probe& probe);
  };

}
