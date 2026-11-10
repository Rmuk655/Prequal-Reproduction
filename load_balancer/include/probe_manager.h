#pragma once
#include <chrono>
#include <cstdint>
#include <memory>
#include <vector>

#include "clock.h"
#include "probe_pool.h"
#include "server_state.h"
#include "transport.h"

/*
 * Asynchronous prober for Prequal (paper §4, "Probing rate"). Keeps probing
 * entirely off the query path: on_query() only decides how many probes to send
 * and to whom, then hands them to background thread(s) that do the network
 * I/O and fold replies into the ProbePool as they arrive.
 *
 *  - Rate: r_probe probes per query on average. A fractional accumulator issues
 *    floor or ceil(r_probe) per call, deterministically averaging to r_probe.
 *  - Targets: chosen uniformly at random without replacement per query.
 *  - Idle probing: if on_query() hasn't been called for idle_probe_interval,
 *    one random server is probed (and again every interval while idle), so the
 *    pool isn't empty/stale when traffic resumes.
 *  - Connections: one persistent probe connection per server, owned by the
 *    background side and opened lazily with a connect bounded by probe_timeout
 *    (and cancelled by stop()); on failure it is dropped and retried with
 *    backoff. A probe whose PROBE_RESP doesn't arrive within probe_timeout
 *    counts as failed, but only that probe: the connection and other pipelined
 *    probes on it are kept, and the late reply is dropped when it arrives
 *    (request ids are unique, so it can't match another probe). Connections
 *    are reset only on EOF, I/O errors or malformed / unexpected frames.
 *
 * Thread safety: on_query() and the counters may be called from any thread.
 * start()/stop() are idempotent; stop() joins all threads; the destructor stops.
 *
 * Usage Example
 *
 * #include "probe_manager.h"
 *
 * lb::ProbePool pool(pool_params);
 * lb::ProbeManager pm(servers, transport::make_tcp(), pool, lb::ProbeParams{});
 * pm.start();
 * pm.on_query();          // per query; returns immediately
 * ...
 * pm.stop();
 */

namespace lb {

  struct ProbeParams {
    double r_probe = 3.0;
    clock_utils::Duration probe_timeout = std::chrono::milliseconds(50);
    clock_utils::Duration idle_probe_interval = std::chrono::milliseconds(100);
    clock_utils::Duration min_backoff = std::chrono::milliseconds(10);
    clock_utils::Duration max_backoff = std::chrono::seconds(1);
    uint64_t seed = 1;
    // Prequal + RTT: add the client-measured probe round-trip time to the
    // backend's reported latency, so HCL sees network delay. Off by default.
    bool add_rtt = false;
  };

  // Probe overhead counters (exposed via Policy/Router for metrics).
  struct ProbeStats {
    uint64_t sent = 0;       // PROBE frames written
    uint64_t received = 0;   // valid PROBE_RESP folded into the pool
    uint64_t failed = 0;     // connect/send/recv failures, timeouts, malformed replies
  };

  class ProbeManager {
   public:
    ProbeManager(const std::vector<ServerInfo>& servers,
                 std::shared_ptr<transport::Transport> transport,
                 ProbePool& pool,
                 ProbeParams params);
    ~ProbeManager();

    ProbeManager(const ProbeManager&) = delete;
    ProbeManager& operator=(const ProbeManager&) = delete;

    void start();
    void stop();
    bool running() const;

    // Non-blocking: enqueue this query's probes for the background prober.
    // Safe to call before start() (targets are queued/dropped, never block).
    void on_query();

    uint64_t probes_sent() const;
    uint64_t probes_received() const;
    uint64_t probes_failed() const;
    ProbeStats stats() const;

    const ProbeParams& params() const;

   private:
    struct Impl;                   // threads, queues, connections; in probe_manager.cpp
    std::unique_ptr<Impl> impl_;
  };

}
