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
    auto now = clock_utils::now();
    const int n = static_cast<int>(servers_->size());
    int chosen = -1;

    // Client-side health, fail-open: if nothing is healthy every server counts.
    std::vector<int> healthy = healthy_indices(*state_, now);
    std::vector<char> eligible(static_cast<size_t>(n), 0);
    for (int i : healthy) eligible[static_cast<size_t>(i)] = 1;

    // A recommendation may be dropped by the caller's outstanding-request
    // cap. Do not spend reuse or probe/removal budgets until on_send().
    std::optional<int> s = pool_.select(now, [&eligible, n](int server) {
      return server >= 0 && server < n && eligible[static_cast<size_t>(server)];
    }, true);
    if (s) chosen = *s;

    if (chosen < 0) {
      {
        std::lock_guard<std::mutex> lk(mu_);
        chosen = pick_uniform(healthy, rng_);
      }
      if (chosen >= 0) fallbacks_.fetch_add(1, std::memory_order_relaxed);
    }

    return chosen;
  }

  void PrequalPolicy::on_send(int server) {
    // Account the actual destination, including a random fallback.
    pool_.on_send(server);
    manager_->on_query();
    pool_.remove_per_query();
  }

}
