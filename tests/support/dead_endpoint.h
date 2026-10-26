#pragma once
#include <vector>

#include "transport.h"

/*
 * An endpoint that refuses connections for as long as this object lives.
 *
 * Holds a TCP socket bound to 127.0.0.1:0 that never calls listen(). Linux
 * answers a SYN to a bound, non-listening port with RST, so connect() fails
 * fast with ECONNREFUSED, and - unlike "start a server, note its port, stop
 * it" - the port can't be handed to someone else (e.g. a FakeBackend in a
 * parallel `ctest -j` process) while we hold it.
 *
 * Usage Example
 *
 * #include "support/dead_endpoint.h"
 *
 * test_support::DeadEndpoint dead;           // keep alive for the whole test
 * REQUIRE(dead.ok());
 * servers.push_back({1, dead.endpoint(), 1.0});
 *
 * BlackholeEndpoint is the nastier sibling: connect() to it neither succeeds
 * nor fails, it just hangs (like a host that silently drops SYNs). It is a
 * listener with backlog 0 whose accept queue is kept full by never-accepted
 * filler connections; Linux drops SYNs to a full accept queue, so the client
 * keeps retransmitting until its own timeout.
 *
 * test_support::BlackholeEndpoint hole;
 * REQUIRE(hole.ok());                       // false if the trick didn't take
 * auto c = tp->connect_timeout(hole.endpoint(), 100);   // nullptr after ~100 ms
 */

namespace test_support {

  class DeadEndpoint {
   public:
    DeadEndpoint();
    ~DeadEndpoint();

    DeadEndpoint(const DeadEndpoint&) = delete;
    DeadEndpoint& operator=(const DeadEndpoint&) = delete;

    bool ok() const { return fd_ >= 0; }
    // {"127.0.0.1", "<port>"}; {"127.0.0.1", "1"} if the socket couldn't be set up.
    transport::Endpoint endpoint() const { return ep_; }

   private:
    int fd_ = -1;
    transport::Endpoint ep_{"127.0.0.1", "1"};
  };

  class BlackholeEndpoint {
   public:
    BlackholeEndpoint();
    ~BlackholeEndpoint();

    BlackholeEndpoint(const BlackholeEndpoint&) = delete;
    BlackholeEndpoint& operator=(const BlackholeEndpoint&) = delete;

    // True once a probe connect was observed to hang.
    bool ok() const { return ok_; }
    transport::Endpoint endpoint() const { return ep_; }

   private:
    int listen_fd_ = -1;
    std::vector<int> fillers_;
    bool ok_ = false;
    transport::Endpoint ep_{"127.0.0.1", "1"};
  };

}
