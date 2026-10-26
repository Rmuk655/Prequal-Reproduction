#include "support/fake_backend.h"

#include <cerrno>
#include <condition_variable>
#include <cstring>
#include <functional>
#include <list>
#include <mutex>
#include <queue>
#include <thread>
#include <utility>
#include <vector>

#include <netinet/in.h>
#include <poll.h>
#include <sys/socket.h>

#include "wire.h"

namespace test_support {

  namespace {

    using SteadyClock = std::chrono::steady_clock;

    // A reply (QUERY_RESP, or a delayed PROBE_RESP) waiting for its delay.
    struct PendingReply {
      SteadyClock::time_point due;
      uint64_t seq;               // FIFO among equal due times
      wire::Frame frame;
      bool query = true;          // counts in in_flight (probe replies don't)
    };

    struct LaterFirst {
      bool operator()(const PendingReply& a, const PendingReply& b) const {
        if (a.due != b.due) return a.due > b.due;
        return a.seq > b.seq;
      }
    };

    // One accepted client connection: a reader thread parses frames, a timer
    // thread sends delayed query replies. Delays therefore overlap (pipelined
    // queries really are concurrent) without a thread per query.
    struct Conn {
      std::unique_ptr<transport::Connection> c;
      std::mutex write_mu;

      std::mutex q_mu;
      std::condition_variable q_cv;
      std::priority_queue<PendingReply, std::vector<PendingReply>, LaterFirst> q;
      uint64_t next_seq = 0;
      bool closing = false;       // under q_mu: timer thread should exit

      std::thread reader;
      std::thread timer;
      std::atomic<bool> reader_done{false};
      std::atomic<bool> timer_done{false};

      // shutdown() (not close()) so a recv() blocked in the reader wakes up
      // with EOF; the fd itself is closed only after both threads are joined.
      void shutdown_socket() {
        int fd = c->fd();
        if (fd >= 0) ::shutdown(fd, SHUT_RDWR);
      }

      bool send(const wire::Frame& f) {
        std::lock_guard<std::mutex> lk(write_mu);
        return wire::send_frame(*c, f);
      }
    };

  }  // namespace

  struct FakeBackend::Impl {
    explicit Impl(FakeBackendOptions o) : opts(std::move(o)) {}

    mutable std::mutex opt_mu;
    FakeBackendOptions opts;

    std::unique_ptr<transport::Transport> tp = transport::make_tcp();
    std::unique_ptr<transport::Listener> listener;
    uint16_t port = 0;

    std::thread accept_thread;
    std::atomic<bool> running{false};
    std::atomic<bool> stopping{false};

    mutable std::mutex conns_mu;
    std::list<std::shared_ptr<Conn>> conns;

    std::atomic<uint64_t> queries{0};
    std::atomic<uint64_t> probes{0};
    std::atomic<uint64_t> health{0};
    std::atomic<uint64_t> accepted{0};
    std::atomic<int64_t> in_flight{0};

    FakeBackendOptions options() const {
      std::lock_guard<std::mutex> lk(opt_mu);
      return opts;
    }

    void accept_loop() {
      int lfd = listener->fd();
      while (!stopping.load()) {
        // Poll with a short timeout instead of blocking in accept(), so stop()
        // only has to flip a flag.
        pollfd pfd{lfd, POLLIN, 0};
        int rc = ::poll(&pfd, 1, 20);
        reap();
        if (rc <= 0) continue;
        if (stopping.load()) break;

        auto c = listener->accept();
        if (!c) continue;
        accepted.fetch_add(1);

        auto conn = std::make_shared<Conn>();
        conn->c = std::move(c);
        // Raw pointer: `conns` keeps the Conn alive until its threads are joined,
        // and a thread must never hold the last reference to its own Conn.
        Conn* raw = conn.get();
        conn->reader = std::thread([this, raw] { reader_loop(*raw); });
        conn->timer = std::thread([this, raw] { timer_loop(*raw); });
        std::lock_guard<std::mutex> lk(conns_mu);
        conns.push_back(std::move(conn));
      }
    }

    // Joins connections whose threads have both exited (client went away).
    void reap() {
      std::list<std::shared_ptr<Conn>> dead;
      {
        std::lock_guard<std::mutex> lk(conns_mu);
        for (auto it = conns.begin(); it != conns.end();) {
          if ((*it)->reader_done.load() && (*it)->timer_done.load()) {
            dead.push_back(*it);
            it = conns.erase(it);
          } else {
            ++it;
          }
        }
      }
      for (auto& conn : dead) join_and_close(*conn);
    }

    static void join_and_close(Conn& conn) {
      if (conn.reader.joinable()) conn.reader.join();
      if (conn.timer.joinable()) conn.timer.join();
      conn.c->close();
    }

    void reader_loop(Conn& conn) {
      while (!stopping.load()) {
        wire::Frame f;
        if (!wire::recv_frame(*conn.c, f)) break;

        if (f.type == wire::MsgType::QUERY) {
          queries.fetch_add(1);
          FakeBackendOptions o = options();
          if (o.close_on_query) {
            conn.shutdown_socket();
            break;
          }
          wire::Query q;
          if (!wire::decode_payload(f.payload, q)) break;   // corrupt stream

          std::chrono::microseconds delay = o.delay_fn ? o.delay_fn(q.cost) : o.fixed_delay;
          if (delay.count() < 0) delay = std::chrono::microseconds(0);
          wire::Status st = o.fail_queries ? wire::Status::ERROR : wire::Status::OK;
          wire::Frame resp = wire::make_query_resp(f.request_id, st,
                                                   static_cast<uint64_t>(delay.count()));
          in_flight.fetch_add(1);
          if (delay.count() == 0) {
            if (!conn.send(resp)) conn.shutdown_socket();
            in_flight.fetch_sub(1);
          } else {
            std::lock_guard<std::mutex> lk(conn.q_mu);
            conn.q.push(PendingReply{SteadyClock::now() + delay, conn.next_seq++, std::move(resp)});
            conn.q_cv.notify_one();
          }
        } else if (f.type == wire::MsgType::PROBE) {
          probes.fetch_add(1);
          FakeBackendOptions o = options();
          if (o.ignore_probes) continue;
          uint32_t rif;
          uint64_t lat;
          if (o.auto_probe) {
            int64_t n = in_flight.load();
            rif = static_cast<uint32_t>(n < 0 ? 0 : n);
            lat = static_cast<uint64_t>(o.fixed_delay.count() < 0 ? 0 : o.fixed_delay.count());
          } else {
            rif = o.probe_rif;
            lat = o.probe_latency_us;
          }
          wire::Frame resp = wire::make_probe_resp(f.request_id, rif, lat);
          if (o.probe_delay.count() > 0) {
            std::lock_guard<std::mutex> lk(conn.q_mu);
            conn.q.push(PendingReply{SteadyClock::now() + o.probe_delay, conn.next_seq++,
                                     std::move(resp), /*query=*/false});
            conn.q_cv.notify_one();
          } else if (!conn.send(resp)) {
            conn.shutdown_socket();
          }
        } else if (f.type == wire::MsgType::HEALTH) {
          health.fetch_add(1);
          FakeBackendOptions o = options();
          if (!conn.send(wire::make_health_resp(f.request_id, !o.fail_queries))) conn.shutdown_socket();
        }
        // Reply types arriving at a backend are ignored.
      }

      {
        std::lock_guard<std::mutex> lk(conn.q_mu);
        conn.closing = true;
      }
      conn.q_cv.notify_all();
      conn.reader_done.store(true);
    }

    void timer_loop(Conn& conn) {
      std::unique_lock<std::mutex> lk(conn.q_mu);
      while (!conn.closing) {
        if (conn.q.empty()) {
          conn.q_cv.wait(lk);
          continue;
        }
        SteadyClock::time_point due = conn.q.top().due;
        if (SteadyClock::now() < due) {
          conn.q_cv.wait_until(lk, due);
          continue;
        }
        wire::Frame f = conn.q.top().frame;
        bool query = conn.q.top().query;
        conn.q.pop();
        lk.unlock();
        if (!conn.send(f)) conn.shutdown_socket();
        if (query) in_flight.fetch_sub(1);
        lk.lock();
      }
      // Connection is going away: queued replies are never sent.
      while (!conn.q.empty()) {
        if (conn.q.top().query) in_flight.fetch_sub(1);
        conn.q.pop();
      }
      lk.unlock();
      conn.timer_done.store(true);
    }

    void stop() {
      if (!running.load()) return;
      stopping.store(true);
      if (accept_thread.joinable()) accept_thread.join();
      if (listener) listener->close();

      std::list<std::shared_ptr<Conn>> all;
      {
        std::lock_guard<std::mutex> lk(conns_mu);
        all.swap(conns);
      }
      for (auto& conn : all) {
        conn->shutdown_socket();
        {
          std::lock_guard<std::mutex> lk(conn->q_mu);
          conn->closing = true;
        }
        conn->q_cv.notify_all();
      }
      for (auto& conn : all) join_and_close(*conn);
      listener.reset();
      running.store(false);
    }
  };

  FakeBackend::FakeBackend(FakeBackendOptions opts) : impl_(std::make_unique<Impl>(std::move(opts))) {}

  FakeBackend::~FakeBackend() { stop(); }

  bool FakeBackend::start() {
    if (impl_->running.load()) return true;

    impl_->listener = impl_->tp->listen({"127.0.0.1", "0"});
    if (!impl_->listener) return false;

    // Port 0 lets the kernel pick a free ephemeral port; ask which one.
    sockaddr_storage addr;
    socklen_t len = sizeof(addr);
    std::memset(&addr, 0, sizeof(addr));
    if (::getsockname(impl_->listener->fd(), reinterpret_cast<sockaddr*>(&addr), &len) != 0) {
      impl_->listener.reset();
      return false;
    }
    if (addr.ss_family == AF_INET) {
      impl_->port = ntohs(reinterpret_cast<sockaddr_in*>(&addr)->sin_port);
    } else if (addr.ss_family == AF_INET6) {
      impl_->port = ntohs(reinterpret_cast<sockaddr_in6*>(&addr)->sin6_port);
    } else {
      impl_->listener.reset();
      return false;
    }

    impl_->queries = 0;
    impl_->probes = 0;
    impl_->health = 0;
    impl_->accepted = 0;
    impl_->in_flight = 0;
    impl_->stopping.store(false);
    impl_->running.store(true);
    impl_->accept_thread = std::thread([this] { impl_->accept_loop(); });
    return true;
  }

  void FakeBackend::stop() { impl_->stop(); }

  bool FakeBackend::running() const { return impl_->running.load(); }

  transport::Endpoint FakeBackend::endpoint() const {
    return {"127.0.0.1", std::to_string(impl_->port)};
  }

  uint16_t FakeBackend::port() const { return impl_->port; }

  void FakeBackend::set_fixed_delay(std::chrono::microseconds d) {
    std::lock_guard<std::mutex> lk(impl_->opt_mu);
    impl_->opts.fixed_delay = d;
    impl_->opts.delay_fn = nullptr;
  }

  void FakeBackend::set_delay_fn(std::function<std::chrono::microseconds(uint64_t cost)> fn) {
    std::lock_guard<std::mutex> lk(impl_->opt_mu);
    impl_->opts.delay_fn = std::move(fn);
  }

  void FakeBackend::set_probe_reply(uint32_t rif, uint64_t latency_us) {
    std::lock_guard<std::mutex> lk(impl_->opt_mu);
    impl_->opts.auto_probe = false;
    impl_->opts.probe_rif = rif;
    impl_->opts.probe_latency_us = latency_us;
  }

  void FakeBackend::set_auto_probe(bool on) {
    std::lock_guard<std::mutex> lk(impl_->opt_mu);
    impl_->opts.auto_probe = on;
  }

  void FakeBackend::set_ignore_probes(bool on) {
    std::lock_guard<std::mutex> lk(impl_->opt_mu);
    impl_->opts.ignore_probes = on;
  }

  void FakeBackend::set_probe_delay(std::chrono::microseconds d) {
    std::lock_guard<std::mutex> lk(impl_->opt_mu);
    impl_->opts.probe_delay = d;
  }

  void FakeBackend::set_fail_queries(bool on) {
    std::lock_guard<std::mutex> lk(impl_->opt_mu);
    impl_->opts.fail_queries = on;
  }

  void FakeBackend::set_close_on_query(bool on) {
    std::lock_guard<std::mutex> lk(impl_->opt_mu);
    impl_->opts.close_on_query = on;
  }

  void FakeBackend::close_all_connections() {
    std::lock_guard<std::mutex> lk(impl_->conns_mu);
    for (auto& conn : impl_->conns) conn->shutdown_socket();
  }

  uint64_t FakeBackend::queries_received() const { return impl_->queries.load(); }
  uint64_t FakeBackend::probes_received() const { return impl_->probes.load(); }
  uint64_t FakeBackend::health_received() const { return impl_->health.load(); }
  uint64_t FakeBackend::connections_accepted() const { return impl_->accepted.load(); }
  int64_t FakeBackend::in_flight() const { return impl_->in_flight.load(); }

  size_t FakeBackend::open_connections() const {
    std::lock_guard<std::mutex> lk(impl_->conns_mu);
    size_t n = 0;
    for (const auto& conn : impl_->conns) n += conn->reader_done.load() ? 0 : 1;
    return n;
  }

}
