#pragma once
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <memory>

#include "clock.h"
#include "transport.h"

/*
 * Client-local view of every backend: what *this* client has observed, with no
 * network I/O. Baseline policies (least_loaded, ll_po2c, wrr) decide from it,
 * and the Router feeds it on every send/completion.
 *
 * Servers are addressed by index (0..size()-1), the same index the Router's
 * server vector and every Policy::select() use.
 *
 * Thread safety: every method may be called concurrently from any thread.
 *
 * RIF accounting: each on_send(i) must be matched by exactly one
 * on_complete(i, ...), including on errors, timeouts and connection failures;
 * otherwise rif(i) drifts and least-loaded style policies starve that server.
 *
 * Health: after `unhealthy_after` consecutive failed completions a server is
 * marked unhealthy. It becomes healthy again once `cooldown` has elapsed; this
 * is checked lazily by is_healthy(now), and the consecutive-error count is reset
 * at that point. Any successful completion also resets the count.
 *
 * Usage Example
 *
 * #include "server_state.h"
 *
 * lb::ServerState st(3);
 * st.on_send(1);
 * st.on_complete(1, 850.0, true);     // latency in microseconds
 * if (st.is_healthy(1)) use(st.rif(1), st.ewma_latency_us(1));
 */

namespace lb {

  struct ServerInfo {
    int id = 0;                    // informational label; policies use the vector index
    transport::Endpoint endpoint;
    double weight = 1.0;           // static weight (wrr)
  };

  struct ServerStateParams {
    double ewma_alpha = 0.2;       // weight of the newest latency sample
    int unhealthy_after = 3;       // consecutive errors before marking unhealthy
    clock_utils::Duration cooldown = std::chrono::seconds(1);
  };

  class ServerState {
   public:
    explicit ServerState(size_t num_servers, ServerStateParams params = {});
    ~ServerState();

    ServerState(const ServerState&) = delete;
    ServerState& operator=(const ServerState&) = delete;

    size_t size() const;
    const ServerStateParams& params() const;

    // Query dispatched to `server`: RIF++.
    void on_send(int server);
    // Query finished: RIF--, success/error counters, health bookkeeping.
    // The latency EWMA is updated only for ok completions, because fast
    // failures would otherwise make a broken server look attractive.
    void on_complete(int server, double latency_us, bool ok,
                     clock_utils::TimePoint now = clock_utils::now());

    // Client-local requests in flight (signed so an accounting bug shows up as < 0).
    int64_t rif(int server) const;
    int64_t total_rif() const;

    // 0.0 until the first ok completion; see has_latency().
    double ewma_latency_us(int server) const;
    bool has_latency(int server) const;

    uint64_t successes(int server) const;
    uint64_t errors(int server) const;
    int consecutive_errors(int server) const;

    // Lazily re-enables a server whose cooldown has expired (hence `now`).
    bool is_healthy(int server, clock_utils::TimePoint now = clock_utils::now()) const;
    void mark_unhealthy(int server, clock_utils::TimePoint now = clock_utils::now());
    void mark_healthy(int server);

   private:
    struct Slot;                   // per-server atomics/mutex; defined in server_state.cpp
    size_t n_;
    ServerStateParams params_;
    std::unique_ptr<Slot[]> slots_;
  };

}
