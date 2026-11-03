#pragma once
#include <cstdint>
#include <memory>
#include <string>
#include <vector>

#include "probe_manager.h"
#include "probe_pool.h"
#include "server_state.h"
#include "transport.h"

/*
 * Interface every replica-selection rule implements, plus the factory that
 * builds one by name. Concrete classes are declared in policies.h.
 *
 * Contract:
 *  - select() returns a server index in [0, servers.size()), or -1 if there is
 *    nothing to pick (only when there are zero servers, since unhealthy-server
 *    filtering is fail-open; see healthy_indices()).
 *  - select() must be safe to call concurrently and must never block on the
 *    network.
 *  - on_send/on_complete are called by the Router after it has updated the
 *    shared ServerState, so policies may read ServerState there.
 *
 * Usage Example
 *
 * #include "policy.h"
 *
 * lb::PolicyDeps deps;
 * deps.servers = &servers;
 * deps.state = &state;
 * deps.transport = transport;           // probe-based policies and CPU WRR
 * auto p = lb::make_policy("ll_po2c", deps);
 * p->start();
 * int s = p->select();
 */

namespace lb {

  struct SelectionInfo {
    int64_t local_rif = -1;
    int minimum_ties = 0;
    int previous_server = -1;
    std::vector<int> candidates;
    std::vector<int64_t> counts;
    std::vector<int64_t> cache_rifs;
    std::vector<int64_t> cache_age_us;
    std::vector<int64_t> cache_age_upper_us;
    int64_t selected_cache_rif = -1;
    int64_t selected_cache_age_us = -1;
    int64_t selected_cache_age_upper_us = -1;
    bool cache_fallback = false;
    double wrr_selected_weight = -1;
    double wrr_selected_weight_share = -1;
    double wrr_weights_cv = -1;
    int64_t wrr_telemetry_age_us = -1;
    int64_t wrr_weight_report_age_us = -1;
    int wrr_static_fallback = -1;
    PoolSelection pool;
  };

  class Policy {
   public:
    virtual ~Policy() = default;

    virtual int select() = 0;   // server index, -1 if none
    virtual int select_observed(SelectionInfo* info) {
      if (info) *info = {};
      return select();
    }
    virtual void on_send(int server) { (void)server; }
    virtual void on_complete(int server, double latency_us, bool ok) {
      (void)server; (void)latency_us; (void)ok;
    }
    virtual void on_response(int server, double rpc_us, double server_us, double service_us) {
      (void)server; (void)rpc_us; (void)server_us; (void)service_us;
    }
    // Offered QPS for this client, not the policy-dependent completion rate.
    virtual void on_rate(double qps) { (void)qps; }
    virtual std::string name() const = 0;
    virtual void start() {}
    virtual void stop() {}
    // PROBE-frame overhead only; telemetry is a separate measurement.
    virtual ProbeStats probe_stats() const { return {}; }
    virtual ProbeStats telemetry_stats() const { return {}; }
  };

  struct PolicyDeps {
    const std::vector<ServerInfo>* servers = nullptr;   // must outlive the policy
    ServerState* state = nullptr;                       // must outlive the policy
    std::shared_ptr<transport::Transport> transport;    // background probes / telemetry
    PoolParams pool;                                    // prequal; num_servers filled by factory if 0
    ProbeParams probe;                                  // prequal
    uint64_t seed = 1;                                  // base seed for policy RNGs
    bool wrr_dynamic = true;
    std::string wrr_weight_mode = "cpu";                 // cpu telemetry or legacy latency proxy
    double wrr_report_ms = 500;
    double control_time_scale = 1;
    double linear_alpha_us = 1000.0;                    // runner should calibrate at real RIF=1
    double linear_lambda = 0.5;                         // RIF weight; .5 is the paper comparison
    int num_clients = 1;                                // C3's total client count
    double c3_beta = 0.5;                               // EWMA weight of each fresh sample
    double yarp_poll_ms = 500;                          // zero matches Prequal's estimated budget
  };

  // Names: random, round_robin, wrr, least_loaded, ll_po2c, prequal,
  // yarp_po2c, linear, c3. All probe-based policies require a transport.
  // Throws std::invalid_argument on an unknown name, or if deps.servers /
  // deps.state is null (or deps.transport for a probe-based policy).
  std::unique_ptr<Policy> make_policy(const std::string& name, const PolicyDeps& deps);

  // All names make_policy accepts, in the order above (handy for tests/CLI help).
  std::vector<std::string> policy_names();

}
