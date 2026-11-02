#pragma once
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <functional>
#include <mutex>
#include <optional>
#include <random>
#include <vector>

#include "clock.h"
#include "probe.h"

/*
 * Prequal's probe pool (paper §4, "The probe pool" and "Probe reuse and
 * removal"). Holds at most `max_size` recent probe responses and answers
 * "which server should the next query go to?" without touching the network.
 *
 * Probes leave the pool for four reasons:
 *   1. add() on a full pool evicts the oldest probe;
 *   2. probes older than `max_age` expire (checked in select/remove_per_query/expire);
 *   3. a probe is removed once it has been used for its reuse budget;
 *   4. remove_per_query() drops r_remove probes per query on average,
 *      alternating oldest / HCL-worst.
 *
 * Reuse budget (paper eq. 1), m = max_size, n = num_servers:
 *   b_reuse = max(1, (1 + delta) / ((1 - m/n) * r_probe - r_remove))
 * If the denominator is <= 0 (e.g. m >= n, common with few servers) the budget
 * is unlimited (+infinity); age and per-query removal then bound probe life.
 * A fractional budget is randomly rounded to floor/ceil per probe on add(),
 * preserving the expectation.
 *
 * On each committed send the RIF of *every* probe for the chosen server is
 * incremented by 1 (the client just added a query there); latency is left
 * unchanged, as in the paper. Bumping only the chosen entry would let an older
 * duplicate probe for the same server (common when m >= n and reuse is
 * unlimited) keep advertising the pre-query RIF and attract the next query too.
 *
 * select() can be given an eligibility predicate (e.g. "server is healthy"):
 * ineligible probes are ignored, not consumed, so HCL picks the best eligible
 * probe and RIF++ / uses++ land on the server that really gets the query.
 *
 * The HCL threshold comes from raw response history (last 4096 responses,
 * at most one second old), not retained pool entries. Eviction, query reuse,
 * and health filtering must not bias the measured load distribution.
 *
 * Thread safety: all methods lock an internal mutex. Deferred select() is a
 * read-only recommendation, not a reservation. on_send(server) consumes the
 * best entry currently available for that actual server. If another sender
 * consumed it already, use another entry or just bump remaining cached RIFs.
 *
 * Usage Example
 *
 * #include "probe_pool.h"
 *
 * lb::PoolParams p;
 * p.num_servers = 10;
 * lb::ProbePool pool(p, seed);
 * pool.add({3, 2, 900.0, clock_utils::now()});   // server 3, rif 2, 900us
 * auto now = clock_utils::now();
 * std::optional<int> server = pool.select(now);  // nullopt -> caller falls back
 * pool.remove_per_query(now);
 */

namespace lb {

  struct PoolParams {
    size_t max_size = 16;                                        // m
    clock_utils::Duration max_age = std::chrono::seconds(1);
    clock_utils::Duration history_window = std::chrono::seconds(1);
    double q_rif = 0.84;                                         // HCL hot/cold quantile
    double r_probe = 3.0;                                        // probes per query
    double r_remove = 1.0;                                       // removals per query
    double delta = 1.0;                                          // net pool drift rate
    size_t num_servers = 0;                                      // n; Router/factory fill this in
    // select() returns nullopt (caller falls back to random) while fewer
    // eligible probes than this remain after expiry. Paper §4: "it is useful to
    // invoke this fallback whenever the pool occupancy drops below 2".
    // 1 = fall back only when empty.
    size_t min_select_size = 2;
    bool hcl_inclusive = false;  // Figure 9 sensitivity only; preserve strict > by default
  };

  struct PoolSelection {
    int64_t rif_limit = -1;
    bool infinite_limit = false;
    size_t occupancy = 0;
    bool fallback = false;
    bool selected_hot = false;
    double selected_latency_us = -1;
    bool selected_latency_stale = false;
    bool latency_rif_fallback = false;
    int64_t selected_probe_age_us = -1;
    int selected_probe_uses = -1;
    int selected_probe_budget = -1;
    uint64_t expired_total = 0;
  };

  // Paper eq. 1. Returns +infinity when the denominator is <= 0 or num_servers == 0.
  double compute_b_reuse(const PoolParams& params);

  class ProbePool {
   public:
    explicit ProbePool(PoolParams params, uint64_t seed = 1);

    ProbePool(const ProbePool&) = delete;
    ProbePool& operator=(const ProbePool&) = delete;

    // Inserts `probe` (its `uses` is reset to 0); evicts the oldest if full.
    void add(const Probe& probe);

    // Server filter for select(); return false to skip that server's probes.
    using Eligible = std::function<bool(int server)>;
    using Score = std::function<double(const Probe&)>;
    // Alternate pool policies change ranking only, not the pool lifecycle.
    // Callbacks run under the pool lock; they must never call back into the pool.
    void set_scoring(Score score, std::function<void(const Probe&)> fresh = {});

    // Expires stale probes, ranks all probes whose server passes
    // `eligible` (all, if empty), then: uses++ on the chosen probe (removed once
    // uses >= its budget) and rif++ on every probe for that server. Returns the
    // server, or nullopt if fewer than min_select_size eligible probes remain.
    // Ranking uses HCL unless set_scoring supplies an alternate score.
    // Ineligible probes are left untouched. With defer=true only expiry occurs;
    // call on_send(actual_server) once the query really enters the send queue.
    std::optional<int> select(clock_utils::TimePoint now = clock_utils::now(),
                              const Eligible& eligible = {}, bool defer = false,
                              PoolSelection* observation = nullptr);

    // Deferred selection has no accounting side effects. At actual dispatch,
    // consume one current best entry for this server using the same scorer,
    // and bump all its RIFs. Concurrent arrivals may change which entry is best.
    // No pending slot/reservation: concurrent or abandoned selects are safe.
    void on_send(int server, clock_utils::TimePoint now = clock_utils::now());

    // Expires stale probes, then removes floor/ceil(r_remove) probes using a
    // fractional accumulator (r_remove = 0.25 removes one every 4th call),
    // alternating oldest / worst-ranked, starting with oldest. Returns how many
    // were removed by the r_remove rule (expired ones not counted).
    size_t remove_per_query(clock_utils::TimePoint now = clock_utils::now());

    // Drops probes with now - received > max_age. Returns how many.
    size_t expire(clock_utils::TimePoint now = clock_utils::now());

    size_t size() const;
    std::vector<Probe> snapshot() const;   // copy, in insertion order; no expiry
    void clear();

    const PoolParams& params() const { return params_; }
    double b_reuse() const { return b_reuse_; }   // as computed from params (may be inf)

   private:
    struct Entry {
      Probe probe;
      int budget;                  // rounded b_reuse for this probe (INT_MAX if unlimited)
    };

    // Helpers assume mu_ is held.
    size_t expire_locked(clock_utils::TimePoint now);
    std::vector<Probe> probes_locked() const;
    int draw_budget_locked();
    uint32_t threshold_locked(clock_utils::TimePoint now);
    void consume_locked(int server, std::optional<size_t> index);
    std::optional<size_t> best_locked(const std::vector<Probe>& probes,
                                      clock_utils::TimePoint now, bool worst = false);

    mutable std::mutex mu_;
    PoolParams params_;
    double b_reuse_;
    std::mt19937_64 rng_;
    std::vector<Entry> entries_;   // insertion order; "oldest" always means smallest `received`
    std::vector<Probe> history_;   // raw responses, never locally RIF-bumped; <=4096, <=1s
    double remove_acc_ = 0.0;
    bool remove_oldest_next_ = true;
    uint64_t expired_total_ = 0;
    Score score_;
    std::function<void(const Probe&)> fresh_;
  };

}
