#include "candidate_selection.h"

#include <algorithm>
#include <cmath>
#include <numeric>

namespace lb {

  uint32_t rif_quantile(const std::vector<Probe>& probes, double q) {
    if (probes.empty()) return 0;
    std::vector<uint32_t> rifs;
    rifs.reserve(probes.size());
    for (const Probe& p : probes) rifs.push_back(p.rif);

    if (!(q >= 0.0)) q = 0.0;      // also maps NaN to 0
    if (q > 1.0) q = 1.0;
    const size_t n = rifs.size();
    size_t rank = static_cast<size_t>(std::ceil(q * static_cast<double>(n)));
    rank = std::min(std::max<size_t>(rank, 1), n);
    // Only the rank-th element is needed, not a full sort.
    std::nth_element(rifs.begin(), rifs.begin() + (rank - 1), rifs.end());
    return rifs[rank - 1];
  }

  bool is_hot(const Probe& p, uint32_t threshold, double q_rif, bool inclusive) {
    if (!(q_rif < 1.0)) return false;   // q >= 1 (or NaN): infinite RIF limit
    return q_rif <= 0.0 || (inclusive ? p.rif >= threshold : p.rif > threshold);
  }

  uint64_t derive_seed(uint64_t seed, uint64_t stream) {
    uint64_t x = seed ^ stream;
    x += 0x9e3779b97f4a7c15ULL;
    x = (x ^ (x >> 30)) * 0xbf58476d1ce4e5b9ULL;
    x = (x ^ (x >> 27)) * 0x94d049bb133111ebULL;
    return x ^ (x >> 31);
  }

  namespace {

    // True if probe a should be preferred over b for selection among cold probes:
    // lower latency, then lower rif, then newer.
    bool better_cold(const Probe& a, const Probe& b) {
      if (a.latency_us != b.latency_us) return a.latency_us < b.latency_us;
      if (a.rif != b.rif) return a.rif < b.rif;
      return a.received > b.received;
    }

    // Selection when everything is hot: lower rif, then lower latency, then newer.
    bool better_hot(const Probe& a, const Probe& b) {
      if (a.rif != b.rif) return a.rif < b.rif;
      if (a.latency_us != b.latency_us) return a.latency_us < b.latency_us;
      return a.received > b.received;
    }

    // Removal among hot probes: higher rif, then higher latency, then older.
    bool worse_hot(const Probe& a, const Probe& b) {
      if (a.rif != b.rif) return a.rif > b.rif;
      if (a.latency_us != b.latency_us) return a.latency_us > b.latency_us;
      return a.received < b.received;
    }

    // Removal when nothing is hot: higher latency, then higher rif, then older.
    bool worse_cold(const Probe& a, const Probe& b) {
      if (a.latency_us != b.latency_us) return a.latency_us > b.latency_us;
      if (a.rif != b.rif) return a.rif > b.rif;
      return a.received < b.received;
    }

    // Index of the "first" element under `before` among probes passing `keep`;
    // exact ties keep the lower index so results are deterministic.
    template <typename Keep, typename Before>
    std::optional<size_t> arg_best(const std::vector<Probe>& probes, Keep keep, Before before) {
      std::optional<size_t> best;
      for (size_t i = 0; i < probes.size(); ++i) {
        if (!keep(probes[i])) continue;
        if (!best || before(probes[i], probes[*best])) best = i;
      }
      return best;
    }

  }

  std::optional<size_t> hcl_select(const std::vector<Probe>& probes, double q_rif,
                                  std::optional<uint32_t> limit, bool inclusive) {
    if (probes.empty()) return std::nullopt;
    const uint32_t threshold = limit.value_or(rif_quantile(probes, q_rif));
    auto cold = [threshold, q_rif, inclusive](const Probe& p) {
      return !is_hot(p, threshold, q_rif, inclusive);
    };

    const bool missing = std::any_of(probes.begin(), probes.end(), [&](const Probe& p) {
      return cold(p) && p.latency_stale && p.latency_us == 0;
    });
    if (auto i = missing ? arg_best(probes, cold, better_hot)
                         : arg_best(probes, cold, better_cold)) return i;
    // All hot (e.g. q_rif = 0, or all entries exceed history): lowest RIF.
    return arg_best(probes, [](const Probe&) { return true; }, better_hot);
  }

  std::optional<size_t> hcl_worst(const std::vector<Probe>& probes, double q_rif,
                                 std::optional<uint32_t> limit, bool inclusive) {
    if (probes.empty()) return std::nullopt;
    const uint32_t threshold = limit.value_or(rif_quantile(probes, q_rif));
    auto hot = [threshold, q_rif, inclusive](const Probe& p) {
      return is_hot(p, threshold, q_rif, inclusive);
    };

    if (auto i = arg_best(probes, hot, worse_hot)) return i;
    if (std::any_of(probes.begin(), probes.end(), [](const Probe& p) {
          return p.latency_stale && p.latency_us == 0;
        })) return arg_best(probes, [](const Probe&) { return true; }, worse_hot);
    return arg_best(probes, [](const Probe&) { return true; }, worse_cold);
  }

  std::optional<size_t> oldest_index(const std::vector<Probe>& probes) {
    return arg_best(probes, [](const Probe&) { return true; },
                    [](const Probe& a, const Probe& b) { return a.received < b.received; });
  }

  std::vector<size_t> sample_without_replacement(size_t n, size_t k, std::mt19937_64& rng) {
    k = std::min(k, n);
    if (k == 0) return {};
    // Partial Fisher-Yates: the first k slots end up a uniform random k-subset in
    // random order. O(n) memory is fine for server counts.
    std::vector<size_t> idx(n);
    std::iota(idx.begin(), idx.end(), size_t{0});
    for (size_t i = 0; i < k; ++i) {
      std::uniform_int_distribution<size_t> dist(i, n - 1);
      std::swap(idx[i], idx[dist(rng)]);
    }
    idx.resize(k);
    return idx;
  }

  std::vector<int> healthy_indices(const ServerState& state, clock_utils::TimePoint now,
                                   bool fail_open) {
    const int n = static_cast<int>(state.size());
    std::vector<int> out;
    out.reserve(static_cast<size_t>(n));
    for (int i = 0; i < n; ++i) {
      if (state.is_healthy(i, now)) out.push_back(i);
    }
    if (out.empty() && fail_open) {
      for (int i = 0; i < n; ++i) out.push_back(i);
    }
    return out;
  }

  int pick_uniform(const std::vector<int>& candidates, std::mt19937_64& rng) {
    if (candidates.empty()) return -1;
    std::uniform_int_distribution<size_t> dist(0, candidates.size() - 1);
    return candidates[dist(rng)];
  }

}
