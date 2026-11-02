#include "probe_pool.h"

#include <algorithm>
#include <climits>
#include <cmath>
#include <limits>
#include <utility>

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
    expired_total_ += removed;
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
    if (fresh_) fresh_(probe);
    history_.push_back(probe);
    if (history_.size() > 4096) history_.erase(history_.begin());
    Entry e{probe, draw_budget_locked()};
    e.probe.uses = 0;
    entries_.push_back(e);
    // Paper: a probe that would grow the pool past its limit evicts the oldest.
    while (entries_.size() > params_.max_size) {
      auto oldest = oldest_index(probes_locked());
      entries_.erase(entries_.begin() + static_cast<std::ptrdiff_t>(*oldest));
    }
  }

  void ProbePool::set_scoring(Score score, std::function<void(const Probe&)> fresh) {
    std::lock_guard<std::mutex> lk(mu_);
    score_ = std::move(score);
    fresh_ = std::move(fresh);
  }

  std::optional<size_t> ProbePool::best_locked(const std::vector<Probe>& probes,
                                               clock_utils::TimePoint now, bool worst) {
    if (!score_) {
      const auto threshold = threshold_locked(now);
      return worst ? hcl_worst(probes, params_.q_rif, threshold, params_.hcl_inclusive)
                   : hcl_select(probes, params_.q_rif, threshold, params_.hcl_inclusive);
    }
    if (probes.empty()) return std::nullopt;
    if (std::any_of(probes.begin(), probes.end(), [](const Probe& p) {
          return p.latency_stale && p.latency_us == 0;
        })) return worst ? hcl_worst(probes, 0) : hcl_select(probes, 0);
    size_t best = 0;
    double value = score_(probes[0]);
    for (size_t i = 1; i < probes.size(); ++i) {
      double next = score_(probes[i]);
      if (worst ? next > value : next < value) {
        best = i;
        value = next;
      }
    }
    return best;
  }

  uint32_t ProbePool::threshold_locked(clock_utils::TimePoint now) {
    history_.erase(std::remove_if(history_.begin(), history_.end(), [this, now](const Probe& p) {
      return now - p.received > params_.history_window;
    }), history_.end());
    return rif_quantile(history_, params_.q_rif);
  }

  void ProbePool::consume_locked(int server, std::optional<size_t> index) {
    for (Entry& e : entries_) if (e.probe.server == server) ++e.probe.rif;
    if (!index) return;
    Entry& e = entries_[*index];
    if (++e.probe.uses >= e.budget)
      entries_.erase(entries_.begin() + static_cast<std::ptrdiff_t>(*index));
  }

  void ProbePool::on_send(int server, clock_utils::TimePoint now) {
    std::lock_guard<std::mutex> lk(mu_);
    expire_locked(now);
    std::vector<Probe> candidates;
    std::vector<size_t> indices;
    for (size_t i = 0; i < entries_.size(); ++i) {
      if (entries_[i].probe.server != server) continue;
      candidates.push_back(entries_[i].probe);
      indices.push_back(i);
    }
    auto best = best_locked(candidates, now);
    consume_locked(server, best ? std::optional<size_t>(indices[*best]) : std::nullopt);
  }

  std::optional<int> ProbePool::select(clock_utils::TimePoint now, const Eligible& eligible,
                                      bool defer, PoolSelection* observation) {
    std::lock_guard<std::mutex> lk(mu_);
    expire_locked(now);

    // Retained entries are biased by eviction and reuse. Keep the RIF limit
    // independent by computing it from fresh, unmodified response history.
    std::vector<Probe> cand;
    std::vector<size_t> where;   // cand[i] is entries_[where[i]]
    cand.reserve(entries_.size());
    where.reserve(entries_.size());
    for (size_t i = 0; i < entries_.size(); ++i) {
      if (eligible && !eligible(entries_[i].probe.server)) continue;
      cand.push_back(entries_[i].probe);
      where.push_back(i);
    }
    uint32_t observed_limit = 0;
    if (observation) {
      observed_limit = threshold_locked(now);
      *observation = {};
      observation->expired_total = expired_total_;
      observation->infinite_limit = params_.q_rif >= 1;
      if (!observation->infinite_limit)
        observation->rif_limit = params_.q_rif <= 0 ? 0 : observed_limit;
      observation->occupancy = cand.size();
      observation->fallback = cand.empty() || cand.size() < params_.min_select_size;
    }
    if (cand.empty() || cand.size() < params_.min_select_size) return std::nullopt;

    auto pick = best_locked(cand, now);
    if (!pick) return std::nullopt;
    const size_t idx = where[*pick];
    const int server = entries_[idx].probe.server;
    if (observation) {
      observation->selected_hot = is_hot(cand[*pick], observed_limit, params_.q_rif,
                                          params_.hcl_inclusive);
      observation->selected_latency_us = cand[*pick].latency_us;
      observation->selected_latency_stale = cand[*pick].latency_stale;
      observation->selected_probe_age_us = std::chrono::duration_cast<std::chrono::microseconds>(
          now - cand[*pick].received).count();
      observation->selected_probe_uses = cand[*pick].uses;
      observation->selected_probe_budget = entries_[idx].budget;
      observation->latency_rif_fallback = std::any_of(cand.begin(), cand.end(), [&](const Probe& p) {
        return p.latency_stale && p.latency_us == 0 &&
               (score_ || !is_hot(p, observed_limit, params_.q_rif, params_.hcl_inclusive));
      });
    }

    if (!defer) consume_locked(server, idx);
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
                                                      : best_locked(probes, now, true);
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
    history_.clear();
  }

}
