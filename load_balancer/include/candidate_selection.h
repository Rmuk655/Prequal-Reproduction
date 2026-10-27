#pragma once
#include <cstddef>
#include <cstdint>
#include <optional>
#include <random>
#include <vector>

#include "clock.h"
#include "probe.h"
#include "server_state.h"

/*
 * Pure, stateless helpers behind Prequal's hot-cold lexicographic (HCL) rule
 * and the baseline policies. No locking, no clocks read, no I/O, so each one is
 * unit-testable on hand-built inputs.
 *
 * HCL definitions (paper §4 "Replica selection" and §5.3):
 *   threshold = rif_quantile(probes, q_rif)            (nearest rank)
 *   q_rif <  1:  hot iff probe.rif >= threshold
 *   q_rif == 1:  nothing is hot (the RIF limit is infinite)
 *   cold = not hot
 * Why ">=" rather than ">": the threshold is one of the pool's own RIFs, and
 * with nearest rank ceil(q*N) == N for small pools (N <= 6 at q = 0.84), so
 * ">" would make the maximum RIF never hot and silently turn RIF control off.
 * The paper (§5.3) is explicit that for any Q_RIF < 1 "any replica tied for
 * the max is considered hot", and only Q_RIF = 1 makes everything cold.
 *
 *   q_rif = 0     -> threshold = min RIF: everything hot -> lowest RIF wins
 *                    (RIF-only control; latency only breaks ties)
 *   q_rif = 0.999 -> threshold = max RIF (N < 1000): only max-RIF probes hot
 *   q_rif = 1     -> nothing hot (latency-only control)
 *
 * Usage Example
 *
 * #include "candidate_selection.h"
 *
 * std::vector<lb::Probe> pool = ...;
 * if (auto i = lb::hcl_select(pool, 0.84)) route_to(pool[*i].server);
 */

namespace lb {

  // Nearest-rank quantile of the probes' RIFs: sort ascending, take element
  // max(1, ceil(q * N)) - 1. q is clamped to [0, 1]. Returns 0 for an empty vector.
  uint32_t rif_quantile(const std::vector<Probe>& probes, double q);

  // The hot/cold rule above for one probe, given the pool's threshold.
  bool is_hot(const Probe& p, uint32_t threshold, double q_rif);

  // Index (into `probes`) of the probe HCL would pick, nullopt if empty.
  //   all hot  -> lowest rif; ties: lower latency, then newer `received`
  //   else     -> among cold, lowest latency; ties: lower rif, then newer `received`
  std::optional<size_t> hcl_select(const std::vector<Probe>& probes, double q_rif);

  // Index of the probe HCL considers worst (for pool removal), nullopt if empty.
  //   any hot  -> among hot, highest rif; ties: higher latency, then older `received`
  //   else     -> highest latency; ties: higher rif, then older `received`
  std::optional<size_t> hcl_worst(const std::vector<Probe>& probes, double q_rif);

  // Index of the probe with the oldest `received`, nullopt if empty.
  std::optional<size_t> oldest_index(const std::vector<Probe>& probes);

  // k distinct values from [0, n), uniformly at random, in random order.
  // k is clamped to n. Deterministic for a given rng state.
  std::vector<size_t> sample_without_replacement(size_t n, size_t k, std::mt19937_64& rng);

  // Indices i with state.is_healthy(i, now), ascending. If none are healthy and
  // fail_open is true, returns every index instead: sending to a possibly-bad
  // server beats dropping all traffic during a cooldown. Empty only if the
  // state has zero servers (or none healthy with fail_open == false).
  std::vector<int> healthy_indices(const ServerState& state, clock_utils::TimePoint now,
                                   bool fail_open = true);

  // Uniform pick from `candidates`; -1 if empty.
  int pick_uniform(const std::vector<int>& candidates, std::mt19937_64& rng);

  // Independent RNG stream for component `stream` from one user-facing seed
  // (splitmix64 of seed ^ stream). Every component seeds through this with its
  // own constant so no two share an mt19937_64 sequence: e.g. the arrival
  // process and a policy's server picks must stay uncorrelated.
  uint64_t derive_seed(uint64_t seed, uint64_t stream);

  // Stream ids for derive_seed (arbitrary distinct constants).
  namespace seed_stream {
    constexpr uint64_t kPolicy = 0x706f6c6963790001ULL;          // baseline policies' RNG
    constexpr uint64_t kPrequalFallback = 0x706f6c6963790002ULL;
    constexpr uint64_t kProbePool = 0x706f6c6963790003ULL;       // reuse-budget rounding
    constexpr uint64_t kProbeTargets = 0x706f6c6963790004ULL;    // ProbeManager target sampling
    constexpr uint64_t kProbeIdle = 0x706f6c6963790005ULL;       // + worker index
    constexpr uint64_t kArrivals = 0x776b6c6400000001ULL;        // workload generator
    constexpr uint64_t kCosts = 0x776b6c6400000002ULL;
  }

}
