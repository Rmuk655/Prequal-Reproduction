#pragma once
#include <atomic>
#include <chrono>
#include <cstdint>
#include <functional>
#include <memory>

#include "transport.h"

/*
 * In-process fake backend for tests. Listens on 127.0.0.1 with an ephemeral
 * port (listen on port "0", then getsockname() on the listener fd) and speaks
 * the wire protocol (common/include/wire.h):
 *
 *   QUERY  -> sleeps for the configured delay, replies QUERY_RESP
 *             (status OK, or ERROR when fail_queries), server_latency_us = delay
 *   PROBE  -> PROBE_RESP with either the fixed (rif, latency_us) or, in auto
 *             mode, the real current in-flight query count and the delay;
 *             sent after probe_delay (0 = immediately)
 *   HEALTH -> HEALTH_RESP(healthy = !fail_queries)
 *
 * One thread per connection reads frames. Queries on a connection are handled
 * concurrently (each delayed query runs on its own worker so pipelined requests
 * overlap and in_flight() reflects real concurrency); replies are written under
 * a per-connection write mutex, so they may go out of order (match by id).
 *
 * All setters are thread-safe and take effect for subsequent frames.
 * stop() closes the listener and all connections and joins every thread; it is
 * idempotent and called by the destructor.
 *
 * Usage Example
 *
 * #include "support/fake_backend.h"
 *
 * test_support::FakeBackend be;
 * be.set_fixed_delay(std::chrono::milliseconds(2));
 * be.set_probe_reply(50, 20000);           // report as heavily loaded
 * REQUIRE(be.start());
 * lb::ServerInfo s{0, be.endpoint(), 1.0};
 * ...
 * be.stop();
 */

namespace test_support {

  struct FakeBackendOptions {
    std::chrono::microseconds fixed_delay{0};
    // If set, overrides fixed_delay: delay as a function of the query's cost.
    std::function<std::chrono::microseconds(uint64_t cost)> delay_fn;

    bool auto_probe = true;        // reply with real in-flight count + current delay
    uint32_t probe_rif = 0;        // used when auto_probe == false
    uint64_t probe_latency_us = 0; // used when auto_probe == false

    bool ignore_probes = false;    // read PROBEs but never reply (probe timeouts)
    std::chrono::microseconds probe_delay{0};   // delay before each PROBE_RESP (late replies)
    bool fail_queries = false;     // reply QUERY_RESP with Status::ERROR
    bool close_on_query = false;   // close the connection upon receiving a QUERY
  };

  class FakeBackend {
   public:
    explicit FakeBackend(FakeBackendOptions opts = {});
    ~FakeBackend();

    FakeBackend(const FakeBackend&) = delete;
    FakeBackend& operator=(const FakeBackend&) = delete;

    // Binds 127.0.0.1:0 and starts the accept thread. False on failure.
    bool start();
    void stop();
    bool running() const;

    // Valid after a successful start().
    transport::Endpoint endpoint() const;   // {"127.0.0.1", "<port>"}
    uint16_t port() const;

    // Runtime knobs. set_fixed_delay clears any delay_fn;
    // set_probe_reply switches auto_probe off.
    void set_fixed_delay(std::chrono::microseconds d);
    void set_delay_fn(std::function<std::chrono::microseconds(uint64_t cost)> fn);
    void set_probe_reply(uint32_t rif, uint64_t latency_us);
    void set_auto_probe(bool on);
    void set_ignore_probes(bool on);
    void set_probe_delay(std::chrono::microseconds d);
    void set_fail_queries(bool on);
    void set_close_on_query(bool on);

    // Closes every open client connection now (listener stays up), to test
    // reconnect paths.
    void close_all_connections();

    // Counters (frames received since start()).
    uint64_t queries_received() const;
    uint64_t probes_received() const;
    uint64_t health_received() const;
    uint64_t connections_accepted() const;
    int64_t in_flight() const;   // queries received but not yet answered
    // Client connections whose reader hasn't seen EOF yet (i.e. still open from
    // the client's side, as far as the backend can tell).
    size_t open_connections() const;

   private:
    struct Impl;                 // listener, threads, connections; in fake_backend.cpp
    std::unique_ptr<Impl> impl_;
  };

}
