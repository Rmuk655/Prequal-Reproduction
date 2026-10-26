#include "policies.h"

#include <algorithm>

#include "candidate_selection.h"

namespace lb {

  namespace {
    // Lets PrequalPolicy be built directly (tests) without the factory having
    // filled in n; b_reuse needs it.
    PoolParams with_num_servers(PoolParams p, const std::vector<ServerInfo>* servers) {
      if (p.num_servers == 0 && servers) p.num_servers = servers->size();
      return p;
    }
  }

  PrequalPolicy::PrequalPolicy(const PolicyDeps& deps)
      : servers_(deps.servers),
        state_(deps.state),
        pool_(with_num_servers(deps.pool, deps.servers),
              derive_seed(deps.seed, seed_stream::kProbePool)),
        manager_(std::make_unique<ProbeManager>(*deps.servers, deps.transport, pool_, deps.probe)),
        rng_(derive_seed(deps.seed, seed_stream::kPrequalFallback)) {}

  PrequalPolicy::~PrequalPolicy() {
    // Stop probing before pool_ goes away (manager_ is destroyed first anyway,
    // but stopping explicitly keeps the order obvious).
    stop();
  }

  void PrequalPolicy::start() { manager_->start(); }

  void PrequalPolicy::stop() { manager_->stop(); }

  ProbeStats PrequalPolicy::probe_stats() const { return manager_->stats(); }

  int PrequalPolicy::select() {
    // 1. Schedule this query's probes; returns immediately (async mode).
    manager_->on_query();

    auto now = clock_utils::now();
    const int n = static_cast<int>(servers_->size());
    int chosen = -1;

    // Client-side health, fail-open: if nothing is healthy every server counts.
    std::vector<int> healthy = healthy_indices(*state_, now);
    std::vector<char> eligible(static_cast<size_t>(n), 0);
    for (int i : healthy) eligible[static_cast<size_t>(i)] = 1;

    // 2. HCL pick from the pool, restricted to healthy servers. A probe-healthy
    //    server can still be failing queries (a fast-failing sinkhole reports
    //    low RIF/latency), so its probes are skipped - not consumed - and the
    //    best probe of a healthy server wins; RIF++ then lands on the server
    //    that actually receives this query.
    std::optional<int> s = pool_.select(now, [&eligible, n](int server) {
      return server >= 0 && server < n && eligible[static_cast<size_t>(server)];
    });
    if (s) chosen = *s;

    if (chosen < 0) {
      {
        std::lock_guard<std::mutex> lk(mu_);
        chosen = pick_uniform(healthy, rng_);
      }
      if (chosen >= 0) fallbacks_.fetch_add(1, std::memory_order_relaxed);
    }

    // 3. Per-query removal keeps the pool fresh (paper's r_remove).
    pool_.remove_per_query(now);
    return chosen;
  }

}
