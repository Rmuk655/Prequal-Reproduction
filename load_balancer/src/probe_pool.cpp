#include "probe_pool.h"

#include <algorithm>
#include <climits>
#include <cmath>
#include <limits>

#include "candidate_selection.h"

namespace lb {

  double compute_b_reuse(const PoolParams& params) {
    const double inf = std::numeric_limits<double>::infinity();
    if (params.num_servers == 0) return inf;
    const double m = static_cast<double>(params.max_size);
    const double n = static_cast<double>(params.num_servers);
    // Paper eq. 1. A non-positive denominator means probes can't run out through
    // reuse, so there's no reason to cap it.
    const double denom = (1.0 - m / n) * params.r_probe - params.r_remove;
    if (!(denom > 0.0)) return inf;
    return std::max(1.0, (1.0 + params.delta) / denom);
  }

  ProbePool::ProbePool(PoolParams params, uint64_t seed)
      : params_(params), b_reuse_(compute_b_reuse(params)), rng_(seed) {}

  int ProbePool::draw_budget_locked() {
    if (!std::isfinite(b_reuse_) || b_reuse_ >= static_cast<double>(INT_MAX)) return INT_MAX;
    const double fl = std::floor(b_reuse_);
    const double frac = b_reuse_ - fl;
    int budget = static_cast<int>(fl);
    // Random rounding keeps E[budget] == b_reuse (paper: "randomly round it").
    if (frac > 0.0) {
      std::uniform_real_distribution<double> u(0.0, 1.0);
      if (u(rng_) < frac) ++budget;
    }
    return std::max(budget, 1);
  }

  size_t ProbePool::expire_locked(clock_utils::TimePoint now) {
    const auto max_age = params_.max_age;
    auto stale = [now, max_age](const Entry& e) { return now - e.probe.received > max_age; };
    auto it = std::remove_if(entries_.begin(), entries_.end(), stale);
    size_t removed = static_cast<size_t>(entries_.end() - it);
    entries_.erase(it, entries_.end());
    return removed;
  }

  std::vector<Probe> ProbePool::probes_locked() const {
    std::vector<Probe> out;
    out.reserve(entries_.size());
    for (const Entry& e : entries_) out.push_back(e.probe);
    return out;
  }

  void ProbePool::add(const Probe& probe) {
    std::lock_guard<std::mutex> lk(mu_);
    Entry e{probe, draw_budget_locked()};
    e.probe.uses = 0;
    entries_.push_back(e);
    // Paper: a probe that would grow the pool past its limit evicts the oldest.
    while (entries_.size() > params_.max_size) {
      auto oldest = oldest_index(probes_locked());
      entries_.erase(entries_.begin() + static_cast<std::ptrdiff_t>(*oldest));
    }
  }

  std::optional<int> ProbePool::select(clock_utils::TimePoint now, const Eligible& eligible) {
    std::lock_guard<std::mutex> lk(mu_);
    expire_locked(now);

    // HCL runs over the eligible probes only (quantile included), so a probe
    // for a server the caller won't use neither wins nor gets consumed.
    std::vector<Probe> cand;
    std::vector<size_t> where;   // cand[i] is entries_[where[i]]
    cand.reserve(entries_.size());
    where.reserve(entries_.size());
    for (size_t i = 0; i < entries_.size(); ++i) {
      if (eligible && !eligible(entries_[i].probe.server)) continue;
      cand.push_back(entries_[i].probe);
      where.push_back(i);
    }
    if (cand.empty() || cand.size() < params_.min_select_size) return std::nullopt;

    auto pick = hcl_select(cand, params_.q_rif);
    if (!pick) return std::nullopt;
    const size_t idx = where[*pick];
    const int server = entries_[idx].probe.server;

    // The client is about to add a query to `server`, so every probe about it
    // now under-reports its RIF by one; latency is left alone, as in the paper.
    for (Entry& e : entries_) {
      if (e.probe.server == server) ++e.probe.rif;
    }
    Entry& e = entries_[idx];
    ++e.probe.uses;
    if (e.probe.uses >= e.budget) entries_.erase(entries_.begin() + static_cast<std::ptrdiff_t>(idx));
    return server;
  }

  size_t ProbePool::remove_per_query(clock_utils::TimePoint now) {
    std::lock_guard<std::mutex> lk(mu_);
    expire_locked(now);

    // Deterministic floor/ceil rounding via an accumulator; the epsilon stops
    // sums like 10 * 0.1 = 0.9999... from skipping a removal.
    // Clamp: removing more than the whole pool per query is meaningless, and a
    // non-finite rate would poison the accumulator (and the size_t cast below).
    double rate = params_.r_remove;
    if (std::isnan(rate) || rate < 0.0) rate = 0.0;
    rate = std::min(rate, static_cast<double>(params_.max_size) + 1.0);   // also caps +inf
    remove_acc_ += rate;
    const double whole = std::floor(remove_acc_ + 1e-9);
    remove_acc_ = std::max(0.0, remove_acc_ - whole);
    size_t want = static_cast<size_t>(whole);

    size_t removed = 0;
    while (removed < want && !entries_.empty()) {
      std::vector<Probe> probes = probes_locked();
      // Alternate oldest (staleness) and HCL-worst (degradation).
      std::optional<size_t> idx = remove_oldest_next_ ? oldest_index(probes)
                                                      : hcl_worst(probes, params_.q_rif);
      if (!idx) break;
      entries_.erase(entries_.begin() + static_cast<std::ptrdiff_t>(*idx));
      remove_oldest_next_ = !remove_oldest_next_;
      ++removed;
    }
    return removed;
  }

  size_t ProbePool::expire(clock_utils::TimePoint now) {
    std::lock_guard<std::mutex> lk(mu_);
    return expire_locked(now);
  }

  size_t ProbePool::size() const {
    std::lock_guard<std::mutex> lk(mu_);
    return entries_.size();
  }

  std::vector<Probe> ProbePool::snapshot() const {
    std::lock_guard<std::mutex> lk(mu_);
    return probes_locked();
  }

  void ProbePool::clear() {
    std::lock_guard<std::mutex> lk(mu_);
    entries_.clear();
  }

}
