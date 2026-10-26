// TcpTransport::connect_timeout: succeeds like connect(), fails fast on a
// refused port, gives up on a black-holed one after the timeout, and can be
// cancelled through an fd.
#include <cerrno>
#include <chrono>
#include <thread>

#include <sys/eventfd.h>
#include <unistd.h>

#include "support/dead_endpoint.h"
#include "support/fake_backend.h"
#include "test_harness.h"
#include "transport.h"
#include "wire.h"

namespace {
  using namespace std::chrono_literals;
  using SteadyClock = std::chrono::steady_clock;
}

TEST(connect_timeout_reaches_live_server) {
  test_support::FakeBackend be;
  be.set_probe_reply(3, 77);
  REQUIRE(be.start());
  auto tp = transport::make_tcp();
  auto conn = tp->connect_timeout(be.endpoint(), 1000);
  REQUIRE(conn != nullptr);
  // The connection is back in blocking mode and usable with the blocking helpers.
  REQUIRE(wire::send_frame(*conn, wire::make_probe(42)));
  wire::Frame f;
  REQUIRE(wire::recv_frame(*conn, f));
  CHECK_EQ(f.request_id, 42u);
  CHECK(f.type == wire::MsgType::PROBE_RESP);
}

TEST(connect_timeout_refused_fails_fast) {
  test_support::DeadEndpoint dead;
  REQUIRE(dead.ok());
  auto tp = transport::make_tcp();
  auto t0 = SteadyClock::now();
  auto conn = tp->connect_timeout(dead.endpoint(), 5000);
  CHECK(conn == nullptr);
  CHECK_EQ(errno, ECONNREFUSED);
  CHECK(SteadyClock::now() - t0 < 1s);
  // Plain connect() agrees: the reserved port is refused, not taken over.
  CHECK(tp->connect(dead.endpoint()) == nullptr);
}

TEST(connect_timeout_bounds_blackholed_connect) {
  test_support::BlackholeEndpoint hole;
  if (!hole.ok()) {
    std::fprintf(stderr, "    (accept-queue black hole not available here; skipped)\n");
    return;
  }
  auto tp = transport::make_tcp();
  auto t0 = SteadyClock::now();
  auto conn = tp->connect_timeout(hole.endpoint(), 150);
  auto took = SteadyClock::now() - t0;
  CHECK(conn == nullptr);
  CHECK_EQ(errno, ETIMEDOUT);
  CHECK(took >= 140ms);
  CHECK(took < 1s);
}

TEST(connect_timeout_cancelled_by_fd) {
  test_support::BlackholeEndpoint hole;
  if (!hole.ok()) {
    std::fprintf(stderr, "    (accept-queue black hole not available here; skipped)\n");
    return;
  }
  int efd = ::eventfd(0, EFD_NONBLOCK | EFD_CLOEXEC);
  REQUIRE(efd >= 0);
  std::thread canceller([efd] {
    std::this_thread::sleep_for(50ms);
    uint64_t one = 1;
    ssize_t r = ::write(efd, &one, sizeof(one));
    (void)r;
  });
  auto tp = transport::make_tcp();
  auto t0 = SteadyClock::now();
  auto conn = tp->connect_timeout(hole.endpoint(), 10000, efd);
  int err = errno;
  auto took = SteadyClock::now() - t0;
  canceller.join();
  ::close(efd);
  CHECK(conn == nullptr);
  CHECK_EQ(err, ECANCELED);
  CHECK(took < 2s);
}
