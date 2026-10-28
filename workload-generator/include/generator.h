#pragma once
#include <atomic>
#include <chrono>
#include <cstdint>
#include <iosfwd>
#include <memory>
#include <string>
#include <vector>

#include "clock.h"
#include "ramp_schedule.h"
#include "router.h"
#include "transport.h"

/*
 * Open-loop workload generator (paper §5 testbed client).
 *
 * Arrivals: a non-homogeneous Poisson process following `schedule`, generated
 * by thinning against schedule.max_rate(): draw exponential gaps at max_rate,
 * keep each candidate with probability rate_at(t) / max_rate. Arrival times,
 * costs and the accept/reject draws are deterministic for a given seed.
 *
 * Open loop: a request is sent at its scheduled time regardless of how many
 * are outstanding; sending never waits for responses. Each server gets one
 * pipelined connection (replies matched by request_id) driven by an event loop
 * or sender/receiver threads.
 *
 * Latency is measured from the *scheduled* arrival time to receipt of the
 * response, so client-side sending delays count against the system (avoids
 * coordinated omission).
 *
 * Per request, in order: route() -> (dropped if -1 or that server already has
 * max_outstanding_per_server outstanding: no on_send/on_complete) ->
 * on_send(server) -> send -> exactly one on_complete(server, latency, ok).
 * Timeouts (no reply within request_timeout) and connection failures complete
 * with ok = false, so router RIF always returns to 0. A backend status of
 * ERROR or OVERLOADED is recorded as an error.
 *
 * Usage Example
 *
 * #include "generator.h"
 *
 * wg::GeneratorConfig gc;
 * gc.schedule = wg::RampSchedule::parse("10s:200");
 * gc.cost_mean = gc.cost_sd = 5000;
 * wg::Generator gen(gc, router, transport);
 * wg::Summary s = gen.run();
 * wg::print_summary(std::cout, s);
 */

namespace wg {

  struct GeneratorConfig {
    struct PolicyPhase {
      double start_s;
      std::string policy;
    };
    RampSchedule schedule;
    double cost_mean = 1000.0;
    double cost_sd = 1000.0;
    uint64_t seed = 1;
    int max_outstanding_per_server = 256;
    clock_utils::Duration request_timeout = std::chrono::seconds(2);
    std::string out_csv;           // empty: don't write per-request CSV
    // All clients receive the same monotonic timestamp from the runner. This
    // prevents process launch order from shifting the load/policy boundaries.
    int64_t start_us = 0;          // absolute steady-clock epoch; 0 starts immediately
    std::vector<PolicyPhase> policy_phases;
    int logical_client_offset = 0;
    bool routing_diagnostics = false;
  };

  // RequestRecord::status values.
  enum RequestStatus : uint8_t {
    kStatusOk = 0,
    kStatusError = 1,     // backend ERROR/OVERLOADED, send failure, connection lost
    kStatusTimeout = 2,   // no reply within request_timeout
    kStatusDropped = 3,   // never sent (no server, or per-server outstanding cap hit)
  };

  struct RequestRecord {
    uint64_t id = 0;
    int64_t scheduled_us = 0;      // scheduled arrival, microseconds since run start
    int server = -1;               // -1 if dropped before routing succeeded
    uint64_t cost = 0;
    double latency_us = 0.0;       // scheduled arrival -> response (or timeout/failure detection)
    uint8_t status = kStatusOk;
    std::string policy;           // owner at dispatch, even if a reply arrives after a switch
    int64_t dispatch_us = 0;
    double rpc_us = 0;            // dispatch -> response, without the client scheduling delay
    uint64_t server_latency_us = 0;
    uint64_t service_time_us = 0;  // server execution elapsed time, without its queue wait
    uint32_t rif_at_admission = 0;
    int logical_client = 0;
    lb::SelectionInfo selection;
  };

  struct Summary {
    uint64_t sent = 0;             // dispatched to a server (== ok + errors + timeouts)
    uint64_t ok = 0;
    uint64_t errors = 0;
    uint64_t timeouts = 0;
    uint64_t dropped = 0;          // not part of `sent`
    // Over OK latencies only, nearest-rank percentiles; 0 if no OK requests.
    double mean_us = 0.0;
    double p50_us = 0.0;
    double p90_us = 0.0;
    double p99_us = 0.0;
    double p999_us = 0.0;
    double duration_s = 0.0;       // arrival phase: run start -> last arrival slot (schedule
                                   // end, or earlier on request_stop); excludes the drain
    double wall_s = 0.0;           // whole run(), including the drain of outstanding requests
    double achieved_qps = 0.0;     // sent / duration_s (comparable with the offered rate)
    uint64_t probes_sent = 0;      // router.probe_stats().sent at end of run
  };

  class Generator {
   public:
    Generator(GeneratorConfig cfg, lb::Router& router,
              std::shared_ptr<transport::Transport> transport);
    // The total schedule is split into independent Poisson client streams.
    // Routing state is private; only the query connections/event loop are shared.
    Generator(GeneratorConfig cfg, std::vector<lb::Router*> routers,
              std::shared_ptr<transport::Transport> transport);
    ~Generator();

    Generator(const Generator&) = delete;
    Generator& operator=(const Generator&) = delete;

    // Blocks until the schedule is done and every outstanding request has
    // completed or timed out. Writes out_csv if set; a write failure throws
    // so the experiment cannot accidentally report success. Call once.
    Summary run();

    // Ends arrivals early (e.g. from a signal handler thread); outstanding
    // requests still drain/time out. Safe from any thread.
    void request_stop() { stop_.store(true); }

    // All records from the last run(), including dropped ones, in id order.
    const std::vector<RequestRecord>& records() const { return records_; }

   private:
    GeneratorConfig cfg_;
    std::vector<lb::Router*> routers_;
    std::shared_ptr<transport::Transport> transport_;
    std::vector<RequestRecord> records_;
    std::atomic<bool> stop_{false};
  };

  // Pure aggregation used by run(); probes_sent is left 0 for the caller and
  // wall_s is set to duration_s (run() overwrites it with the real wall time).
  Summary summarize(const std::vector<RequestRecord>& records, double duration_s);

  // Nearest-rank percentile of an ascending-sorted vector: element
  // max(1, ceil(q * N)) - 1, q in [0, 1]. 0 for an empty vector.
  double percentile_sorted(const std::vector<double>& sorted, double q);

  // Includes request/response timing, logical owner and optional routing diagnostics.
  bool write_csv(const std::string& path, const std::vector<RequestRecord>& records);

  void print_summary(std::ostream& os, const Summary& s);

}
