#include "policies.h"

#include <algorithm>

#include "candidate_selection.h"

namespace lb {

  namespace {
    // Floor for effective weights: keeps a zero/negative-weight server in the
    // rotation (rarely) instead of starving it forever.
    constexpr double kMinWeight = 1e-6;
    // Guards the success_rate / latency division against a 0us EWMA.
    constexpr double kMinLatencyUs = 1.0;
    // Floor for the windowed success rate: an all-error window still leaves the
    // server a sliver of traffic so recovery can be observed.
    constexpr double kMinRate = 0.01;
  }

  WrrPolicy::WrrPolicy(const PolicyDeps& deps, clock_utils::Duration recompute_interval)
      : servers_(deps.servers),
        state_(deps.state),
        dynamic_(deps.wrr_dynamic),
        interval_(recompute_interval),
        last_recompute_(clock_utils::now()) {
    static_weights_.reserve(servers_->size());
    for (const ServerInfo& s : *servers_) {
      static_weights_.push_back(std::max(s.weight, kMinWeight));
    }
    weights_ = static_weights_;
    current_.assign(servers_->size(), 0.0);
    rate_.assign(servers_->size(), 1.0);
    // Zero baselines: the first window covers everything ServerState saw so far.
    prev_ok_.assign(servers_->size(), 0);
    prev_err_.assign(servers_->size(), 0);
  }

  std::vector<double> WrrPolicy::weights() const {
    std::lock_guard<std::mutex> lk(mu_);
    return weights_;
  }

  void WrrPolicy::recompute_weights(clock_utils::TimePoint now) {
    std::lock_guard<std::mutex> lk(mu_);
    if (dynamic_) recompute_locked(now);
  }

  void WrrPolicy::recompute_locked(clock_utils::TimePoint now) {
    last_recompute_ = now;
    const size_t n = static_weights_.size();

    // Raw dynamic weight = success_rate / ewma_latency (higher = more capacity
    // per unit time), with success_rate taken over the window since the last
    // recompute.
    std::vector<double> raw(n, 0.0);
    std::vector<bool> has(n, false);
    double raw_sum = 0.0, static_sum = 0.0;
    size_t with_data = 0;
    for (size_t i = 0; i < n; ++i) {
      int s = static_cast<int>(i);
      uint64_t ok = state_->successes(s);
      uint64_t err = state_->errors(s);
      uint64_t d_ok = ok >= prev_ok_[i] ? ok - prev_ok_[i] : 0;
      uint64_t d_err = err >= prev_err_[i] ? err - prev_err_[i] : 0;
      prev_ok_[i] = ok;
      prev_err_[i] = err;
      if (d_ok + d_err > 0) {
        rate_[i] = static_cast<double>(d_ok) / static_cast<double>(d_ok + d_err);
      } else {
        rate_[i] = 0.5 * (rate_[i] + 1.0);   // no news: drift back towards healthy
      }
      if (!state_->has_latency(s)) continue;
      double rate = std::max(rate_[i], kMinRate);
      double lat = std::max(state_->ewma_latency_us(s), kMinLatencyUs);
      raw[i] = rate / lat;
      has[i] = true;
      raw_sum += raw[i];
      static_sum += static_weights_[i];
      ++with_data;
    }

    // Raw values are ~1e-3 (1/us) while static weights are ~1; rescale so the
    // servers with data keep the same total weight they had statically. That
    // way servers still without data (static fallback) stay comparable.
    double scale = (with_data > 0 && raw_sum > 0.0) ? static_sum / raw_sum : 0.0;
    for (size_t i = 0; i < n; ++i) {
      double w = (has[i] && scale > 0.0) ? raw[i] * scale : static_weights_[i];
      weights_[i] = std::max(w, kMinWeight);
    }
  }

  int WrrPolicy::select() {
    auto now = clock_utils::now();
    std::vector<int> healthy = healthy_indices(*state_, now);
    if (healthy.empty()) return -1;

    std::lock_guard<std::mutex> lk(mu_);
    if (dynamic_ && now - last_recompute_ >= interval_) recompute_locked(now);

    // Smooth WRR (nginx): only healthy servers accrue credit, so an unhealthy
    // server neither gets picked nor builds a backlog of turns meanwhile.
    double total = 0.0;
    int best = -1;
    for (int i : healthy) {
      current_[i] += weights_[i];
      total += weights_[i];
      if (best < 0 || current_[i] > current_[best]) best = i;
    }
    current_[best] -= total;
    return best;
  }

}
