#include "policies.h"

#include <algorithm>
#include <cmath>
#include <stdexcept>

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

  PrequalPolicy::PrequalPolicy(const PolicyDeps& deps, std::string mode)
      : servers_(deps.servers),
        state_(deps.state),
        pool_(with_num_servers(deps.pool, deps.servers),
              derive_seed(deps.seed, seed_stream::kProbePool)),
        manager_(std::make_unique<ProbeManager>(*deps.servers, deps.transport, pool_, deps.probe)),
        rng_(derive_seed(deps.seed, seed_stream::kPrequalFallback)),
        mode_(std::move(mode)), alpha_us_(deps.linear_alpha_us),
        lambda_(deps.linear_lambda),
        num_clients_(deps.num_clients), beta_(deps.c3_beta), estimates_(deps.servers->size()) {
    if (!std::isfinite(alpha_us_) || alpha_us_ <= 0 ||
        !std::isfinite(lambda_) || lambda_ < 0 || lambda_ > 1 ||
        num_clients_ <= 0 || !std::isfinite(beta_) || beta_ <= 0 || beta_ > 1)
      throw std::invalid_argument("invalid linear/C3 parameters");
    if (mode_ != "prequal") {
      pool_.set_scoring([this](const Probe& p) { return score(p); },
                        [this](const Probe& p) { fresh_probe(p); });
    }
  }

  void PrequalPolicy::fresh_probe(const Probe& probe) {
    if (mode_ != "c3" || probe.server < 0 ||
        probe.server >= static_cast<int>(estimates_.size())) return;
    std::lock_guard<std::mutex> lk(estimates_mu_);
    auto& e = estimates_[probe.server];
    e.queue = e.has_queue ? (1 - beta_) * e.queue + beta_ * probe.rif : probe.rif;
    e.has_queue = true;
  }

  double PrequalPolicy::score(const Probe& probe) {
    if (mode_ == "linear")
      return (1 - lambda_) * probe.latency_us + lambda_ * alpha_us_ * probe.rif;
    std::lock_guard<std::mutex> lk(estimates_mu_);
    const auto& e = estimates_.at(probe.server);
    double service = e.has_response ? e.service : std::max(1.0, probe.latency_us);
    double rpc = e.has_response ? e.rpc : service;
    double queue = e.has_queue ? e.queue : probe.rif;
    double qhat = 1.0 + static_cast<double>(state_->rif(probe.server)) * num_clients_ + queue;
    return (rpc - service) + qhat * qhat * qhat * service;
  }

  void PrequalPolicy::on_response(int server, double rpc_us, double server_us,
                                   double service_us) {
    if (mode_ != "c3" || server < 0 || server >= static_cast<int>(estimates_.size()) ||
        !std::isfinite(rpc_us) || rpc_us <= 0) return;
    // Older backends omit service time. Their server elapsed time is the best
    // available fallback, but new backends supply service time without queuing.
    if (!std::isfinite(service_us) || service_us <= 0) service_us = server_us;
    if (!std::isfinite(service_us) || service_us <= 0) service_us = rpc_us;
    std::lock_guard<std::mutex> lk(estimates_mu_);
    auto& e = estimates_[server];
    e.rpc = e.has_response ? (1 - beta_) * e.rpc + beta_ * rpc_us : rpc_us;
    e.service = e.has_response ? (1 - beta_) * e.service + beta_ * service_us : service_us;
    e.has_response = true;
  }

  PrequalPolicy::~PrequalPolicy() {
    // Stop probing before pool_ goes away (manager_ is destroyed first anyway,
    // but stopping explicitly keeps the order obvious).
    stop();
  }

  void PrequalPolicy::start() { manager_->start(); }

  void PrequalPolicy::stop() { manager_->stop(); }

  ProbeStats PrequalPolicy::probe_stats() const { return manager_->stats(); }

  int PrequalPolicy::select() {
    return select_observed(nullptr);
  }

  int PrequalPolicy::select_observed(SelectionInfo* info) {
    if (info) *info = {};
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
    }, true, info ? &info->pool : nullptr);
    if (s) chosen = *s;

    if (chosen < 0) {
      {
        std::lock_guard<std::mutex> lk(mu_);
        chosen = pick_uniform(healthy, rng_);
      }
      if (chosen >= 0) fallbacks_.fetch_add(1, std::memory_order_relaxed);
    }

    if (info && chosen >= 0) info->local_rif = state_->rif(chosen);
    return chosen;
  }

  void PrequalPolicy::on_send(int server) {
    // Account the actual destination, including a random fallback.
    pool_.on_send(server);
    manager_->on_query();
    pool_.remove_per_query();
  }

}
