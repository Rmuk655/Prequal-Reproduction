#pragma once
#include <chrono>
#include <cstdint>
#include <memory>
#include <map>
#include <mutex>
#include <string>
#include <vector>

#include "clock.h"
#include "config.h"
#include "policy.h"
#include "probe_manager.h"
#include "probe_pool.h"
#include "server_state.h"
#include "transport.h"

/*
 * Client-side load balancer facade: owns the ServerState and the selected
 * Policy. The workload generator (or any client) asks route() where to send a
 * query, then reports on_send() when it goes out and on_complete() when it
 * finishes. route() never blocks on the network.
 *
 * Thread safety: route/on_send/on_complete and the accessors may be called
 * concurrently. start()/stop() are idempotent; the destructor stops.
 *
 * Config keys read by from_config() (defaults in parentheses):
 *   policy (prequal)        q_rif (0.84)          r_probe (3)
 *   r_remove (1)            delta (1)             pool_size (16)
 *   probe_max_age_ms (1000) probe_timeout_ms (50) idle_probe_ms (100)
 *   seed (1)                ewma_alpha (0.2)      unhealthy_after (3)
 *   cooldown_ms (1000)      wrr_dynamic (true)    min_select_size (2)
 *   wrr_weight_mode (cpu): cpu uses backend QPS / normalized worker CPU;
 *                         latency keeps the previous client-side proxy.
 *   linear_alpha_us (1000): positive RIF=1 service cost in microseconds;
 *                         the experiment runner must calibrate this value.
 *   linear_lambda (0.5): RIF weight in [0,1]; other values label calibrated runs.
 *   num_clients (1): positive total client count for C3's queue estimate.
 *   c3_beta (0.5): fresh-sample EWMA weight in (0, 1].
 *   yarp_poll_ms (500): fixed interval; zero matches the offered Prequal budget.
 * Ranges are checked (std::runtime_error): rates finite in [0, 1000], *_ms
 * values at most one day, q_rif in [0, 1].
 * r_probe feeds both pool.r_probe (for b_reuse) and probe.r_probe; seed feeds
 * seed and probe.seed.
 *
 * Usage Example
 *
 * #include "router.h"
 *
 * lb::Router router(servers, lb::from_config(cfg), transport::make_tcp());
 * router.start();
 * int s = router.route();
 * router.on_send(s);
 * ... send query to router.servers()[s].endpoint ...
 * router.on_complete(s, latency_us, ok);
 * router.stop();
 */

namespace lb {

  struct RouterConfig {
    std::string policy = "prequal";
    PoolParams pool;               // num_servers is overwritten by Router
    ProbeParams probe;
    uint64_t seed = 1;
    double ewma_alpha = 0.2;
    int unhealthy_after = 3;
    clock_utils::Duration cooldown = std::chrono::seconds(1);
    bool wrr_dynamic = true;
    std::string wrr_weight_mode = "cpu"; // cpu (paper) or latency (legacy client-side proxy)
    double wrr_report_ms = 500;
    double control_time_scale = 1;
    double linear_alpha_us = 1000.0;
    double linear_lambda = 0.5;
    int num_clients = 1;
    double c3_beta = 0.5;
    double yarp_poll_ms = 500;
  };

  // Throws std::runtime_error (from config::Config) on malformed numbers.
  RouterConfig from_config(const config::Config& cfg);

  class Router {
   public:
    // Throws std::invalid_argument on an unknown policy name or empty server list.
    Router(std::vector<ServerInfo> servers, RouterConfig cfg,
           std::shared_ptr<transport::Transport> transport);
    ~Router();

    Router(const Router&) = delete;
    Router& operator=(const Router&) = delete;

    void start();
    void stop();
    // Keep old policies so late replies still reach their original owner.
    // Only the active policy runs its background probing threads.
    void set_policy(const std::string& name);
    void on_rate(double qps);

    // Server index to send the next query to, -1 if none.
    int route(SelectionInfo* info = nullptr);
    // Must be paired 1:1 (on_complete also for errors/timeouts/connection failures).
    void on_send(int server);
    // Scheduled-arrival latency is for reporting. RPC/server/service timings
    // are separate signals used by C3, and never replace that reported latency.
    void on_complete(int server, double latency_us, bool ok, double rpc_us = 0,
                     double server_us = 0, double service_us = 0,
                     const std::string& dispatch_policy = "");

    const std::vector<ServerInfo>& servers() const { return servers_; }
    ServerState& state() { return state_; }
    const ServerState& state() const { return state_; }
    Policy& policy() { return *policy_; }
    std::string policy_name() const;
    ProbeStats probe_stats() const;
    ProbeStats telemetry_stats() const;
    const RouterConfig& config() const { return cfg_; }

   private:
    // Order matters: policy_ holds pointers to servers_ and state_.
    std::vector<ServerInfo> servers_;
    RouterConfig cfg_;
    std::shared_ptr<transport::Transport> transport_;
    ServerState state_;
    std::unique_ptr<Policy> create_policy(const std::string& name);
    mutable std::mutex policy_mu_;
    std::map<std::string, std::unique_ptr<Policy>> policies_;
    Policy* policy_ = nullptr;
    bool started_ = false;
  };

}
