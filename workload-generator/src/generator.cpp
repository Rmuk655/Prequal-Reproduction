#include "generator.h"

#include <algorithm>
#include <cerrno>
#include <cmath>
#include <condition_variable>
#include <cstdio>
#include <cstring>
#include <exception>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <map>
#include <mutex>
#include <ostream>
#include <random>
#include <stdexcept>
#include <thread>

#include <fcntl.h>
#include <sys/epoll.h>
#include <sys/eventfd.h>
#include <unistd.h>

#include "candidate_selection.h"   // lb::derive_seed
#include "cost_distribution.h"
#include "wire.h"

namespace wg {

  namespace {

    using clock_utils::Clock;
    using clock_utils::Duration;
    using clock_utils::TimePoint;

    // epoll tag for the wake-up eventfd; connection tags are (gen << 32) | index.
    constexpr uint64_t kWakeTag = ~uint64_t{0};
    constexpr Duration kMinBackoff = std::chrono::milliseconds(50);
    constexpr Duration kMaxBackoff = std::chrono::seconds(1);
    // A connection counts as having "worked" (so its loss is retried at once,
    // with backoff reset) only if it lived this long or got at least one reply.
    // Otherwise accept-then-close peers would make us reconnect in a hot loop.
    constexpr Duration kStableAfter = std::chrono::milliseconds(100);
    // Bound on one connect attempt. A plain connect() to a host that drops SYNs
    // blocks ~2 minutes, stalling reconnects and the end of run().
    constexpr int kConnectTimeoutMs = 1000;
    // Connector threads: a slow/black-holed server occupies one of them for at
    // most kConnectTimeoutMs while the others keep reconnecting the rest.
    constexpr size_t kMaxConnectors = 4;
    // Longest the dispatcher sleeps in one go, so request_stop() is noticed quickly.
    constexpr Duration kMaxSleep = std::chrono::milliseconds(50);
    constexpr size_t kReadChunk = 64 * 1024;

    double us_between(TimePoint a, TimePoint b) {
      return std::chrono::duration<double, std::micro>(b - a).count();
    }

    double seconds_between(TimePoint a, TimePoint b) {
      return std::chrono::duration<double>(b - a).count();
    }

    struct Pending {
      size_t record;               // index into records
      TimePoint scheduled;         // latency is measured from here
      TimePoint deadline;          // scheduled arrival + request_timeout
      TimePoint dispatched;
    };

    // One pipelined query connection per server. Everything here is guarded by
    // Run::mu_.
    struct ServerConn {
      std::unique_ptr<transport::Connection> conn;   // null while disconnected
      uint32_t gen = 0;            // bumped on every teardown; filters stale epoll events
      bool epollout = false;       // EPOLLOUT currently registered
      std::vector<uint8_t> out;    // encoded frames not yet written
      size_t out_off = 0;
      std::vector<uint8_t> in;     // bytes read but not yet parsed
      size_t in_off = 0;
      // Keyed by request_id (== record index). Ids grow with send time, so the
      // first entry always has the earliest deadline.
      std::map<uint64_t, Pending> pending;
      bool want_connect = false;   // connector should (re)connect this server
      bool connecting = false;     // a connector is inside transport->connect_timeout()
      TimePoint next_attempt{};
      Duration backoff = Duration::zero();
      TimePoint connected_at{};    // when the current connection was installed
      uint64_t replies = 0;        // replies received on the current connection
    };

    struct Completion {
      int server;
      double latency_us;
      bool ok;
      double rpc_us = 0;
      double server_us = 0;
      double service_us = 0;
      std::string policy;
      size_t logical_client = 0;
    };

    /*
     * State for one Generator::run(). Three threads:
     *   dispatcher (the run() caller): sleeps until each scheduled arrival,
     *     routes it and writes the frame with a non-blocking send; leftovers
     *     are queued and flushed by the I/O thread via EPOLLOUT. It never waits
     *     for replies, so the load stays open-loop.
     *   I/O thread: epoll over all query connections; parses replies, matches
     *     them by request_id, expires timed-out requests.
     *   connectors (up to kMaxConnectors): (re)establish broken connections
     *     with backoff and a bounded, cancellable connect, so connecting never
     *     stalls arrivals, reply processing, other servers or shutdown.
     * Router callbacks for completions run outside mu_.
     */
    class Run {
     public:
      Run(const GeneratorConfig& cfg, const std::vector<lb::Router*>& routers,
          std::shared_ptr<transport::Transport> transport,
          std::vector<RequestRecord>& records, std::atomic<bool>& stop)
          : cfg_(cfg), router_(*routers.front()), routers_(routers), transport_(std::move(transport)),
            records_(records), stop_(stop) {}

      ~Run() {
        for (auto& c : conns_) c.conn.reset();
        if (cancel_fd_ >= 0) ::close(cancel_fd_);
        if (evfd_ >= 0) ::close(evfd_);
        if (epfd_ >= 0) ::close(epfd_);
      }

      Summary execute();

     private:
      void connect_initial();
      void dispatch_loop(TimePoint start);
      void dispatch_one(TimePoint start, TimePoint scheduled, uint64_t cost, size_t logical_client);
      void io_loop();
      void connector_loop();

      // All of these require mu_ to be held.
      bool install(size_t s, std::unique_ptr<transport::Connection> conn);
      void schedule_reconnect(ServerConn& c, TimePoint now);
      void fail_connection(size_t s, TimePoint now, std::vector<Completion>& done);
      void complete(size_t s, std::map<uint64_t, Pending>::iterator it, uint8_t status,
                    TimePoint now, std::vector<Completion>& done);
      void flush(size_t s, TimePoint now, std::vector<Completion>& done);
      void set_epollout(size_t s, bool on);
      void handle_readable(size_t s, TimePoint now, std::vector<Completion>& done);
      void handle_frame(size_t s, const wire::Frame& f, TimePoint now,
                        std::vector<Completion>& done);
      void expire(TimePoint now, std::vector<Completion>& done);

      void finish(const std::vector<Completion>& done);
      void wake();
      static uint64_t tag(uint32_t gen, size_t s) {
        return (static_cast<uint64_t>(gen) << 32) | static_cast<uint32_t>(s);
      }

      const GeneratorConfig& cfg_;
      lb::Router& router_;
      const std::vector<lb::Router*>& routers_;
      std::shared_ptr<transport::Transport> transport_;
      std::vector<RequestRecord>& records_;   // guarded by mu_ during the run
      std::atomic<bool>& stop_;

      std::mutex mu_;
      std::condition_variable connect_cv_;
      std::vector<ServerConn> conns_;
      size_t total_pending_ = 0;
      bool dispatch_done_ = false;
      bool shutting_down_ = false;
      size_t max_outstanding_ = 0;    // 0 = unlimited
      int epfd_ = -1;
      int evfd_ = -1;
      int cancel_fd_ = -1;            // eventfd written at shutdown; aborts connects
    };

    Summary Run::execute() {
      const auto& servers = router_.servers();
      const size_t n = servers.size();
      conns_.resize(n);
      max_outstanding_ = cfg_.max_outstanding_per_server > 0
          ? static_cast<size_t>(cfg_.max_outstanding_per_server) : 0;

      epfd_ = ::epoll_create1(EPOLL_CLOEXEC);
      if (epfd_ < 0) throw std::runtime_error(std::string("epoll_create1: ") + std::strerror(errno));
      evfd_ = ::eventfd(0, EFD_NONBLOCK | EFD_CLOEXEC);
      if (evfd_ < 0) throw std::runtime_error(std::string("eventfd: ") + std::strerror(errno));
      epoll_event ev{};
      ev.events = EPOLLIN;
      ev.data.u64 = kWakeTag;
      if (::epoll_ctl(epfd_, EPOLL_CTL_ADD, evfd_, &ev) < 0) {
        throw std::runtime_error(std::string("epoll_ctl: ") + std::strerror(errno));
      }
      cancel_fd_ = ::eventfd(0, EFD_NONBLOCK | EFD_CLOEXEC);
      if (cancel_fd_ < 0) throw std::runtime_error(std::string("eventfd: ") + std::strerror(errno));

      connect_initial();

      records_.clear();
      double expected = cfg_.schedule.expected_requests();
      if (expected > 0 && expected < 5e7) records_.reserve(static_cast<size_t>(expected * 1.1) + 16);

      std::thread io([this] { io_loop(); });
      std::vector<std::thread> connectors;
      for (size_t i = 0; i < std::min(n, kMaxConnectors); ++i)
        connectors.emplace_back([this] { connector_loop(); });

      TimePoint start = cfg_.start_us > 0
          ? TimePoint(std::chrono::duration_cast<Duration>(std::chrono::microseconds(cfg_.start_us)))
          : Clock::now();
      std::exception_ptr err;
      try {
        dispatch_loop(start);
      } catch (...) {
        err = std::current_exception();
      }
      // achieved_qps is measured over the arrival phase only: the drain below
      // can add up to request_timeout for one stuck request.
      TimePoint dispatch_end = Clock::now();
      std::cerr << "workload_generator: arrival phase done; draining requests" << std::endl;

      // Drain: the I/O thread exits once every outstanding request has been
      // answered, failed or timed out.
      {
        std::lock_guard<std::mutex> lk(mu_);
        dispatch_done_ = true;
      }
      wake();
      io.join();
      {
        std::lock_guard<std::mutex> lk(mu_);
        shutting_down_ = true;
      }
      uint64_t one = 1;
      ssize_t wr = ::write(cancel_fd_, &one, sizeof(one));   // abort connects in progress
      (void)wr;
      connect_cv_.notify_all();
      for (auto& t : connectors) t.join();
      TimePoint end = Clock::now();

      if (err) std::rethrow_exception(err);

      std::cerr << "workload_generator: drain done (" << records_.size()
                << " rows); computing summary" << std::endl;
      Summary s = summarize(records_, seconds_between(start, dispatch_end));
      s.wall_s = seconds_between(start, end);
      for (const auto* router : routers_) s.probes_sent += router->probe_stats().sent;
      return s;
    }

    // Connect every server up front, before the clock starts, so the first
    // arrivals don't all fail. In parallel and bounded, so a black-holed server
    // delays the start by at most kConnectTimeoutMs in total. Servers that
    // fail are retried by the connectors.
    void Run::connect_initial() {
      const auto& servers = router_.servers();
      const size_t n = servers.size();
      std::vector<std::unique_ptr<transport::Connection>> conns(n);
      std::vector<std::thread> threads;
      threads.reserve(n);
      for (size_t s = 0; s < n; ++s) {
        threads.emplace_back([this, &servers, &conns, s] {
          conns[s] = transport_->connect_timeout(servers[s].endpoint, kConnectTimeoutMs, cancel_fd_);
        });
      }
      for (auto& t : threads) t.join();

      std::lock_guard<std::mutex> lk(mu_);
      for (size_t s = 0; s < n; ++s) {
        if (!conns[s] || !install(s, std::move(conns[s]))) {
          std::cerr << "workload_generator: cannot connect to server " << s << " ("
                    << servers[s].endpoint.host << ":" << servers[s].endpoint.port
                    << "); will retry\n";
          schedule_reconnect(conns_[s], Clock::now());
        }
      }
    }

    void Run::dispatch_loop(TimePoint start) {
      const RampSchedule& sched = cfg_.schedule;
      const double total = sched.total_seconds();
      const double max_rate = sched.max_rate();
      const TimePoint end = start + sched.total_duration();
      auto update_probe_rate = [&] {
        if (router_.config().yarp_poll_ms != 0) return;
        const double elapsed = seconds_between(start, Clock::now());
        const double rate = elapsed < 0 || elapsed >= total ? 0 : sched.rate_at(elapsed);
        for (auto* router : routers_) router->on_rate(rate / routers_.size());
      };
      update_probe_rate();

      if (!(max_rate > 0.0)) {
        // Nothing to send, but still honour the schedule's length.
        while (!stop_.load() && Clock::now() < end) {
          std::this_thread::sleep_until(std::min(end, Clock::now() + kMaxSleep));
        }
        return;
      }

      // Thinning (Lewis & Shedler): candidates at max_rate, each kept with
      // probability rate(t) / max_rate. Only these draws use `rng`, so the
      // arrival times do not depend on timing or on the router.
      // Each stream is derived from the seed with its own salt: policies seed
      // from the same --seed, and sharing a raw mt19937_64 sequence with them
      // would correlate arrival gaps with server picks.
      std::mt19937_64 rng(lb::derive_seed(cfg_.seed, lb::seed_stream::kArrivals));
      std::exponential_distribution<double> gap(max_rate);
      std::uniform_real_distribution<double> u01(0.0, 1.0);
      // Marking a Poisson stream independently produces independent logical
      // client streams without adding a dispatcher or connection per client.
      std::mt19937_64 clients(lb::derive_seed(cfg_.seed, lb::seed_stream::kLogicalClients));
      std::uniform_int_distribution<size_t> client(0, routers_.size() - 1);
      CostDistribution costs(cfg_.cost_mean, cfg_.cost_sd, 1,
                             lb::derive_seed(cfg_.seed, lb::seed_stream::kCosts));

      double t = 0.0;
      auto next_arrival = [&]() -> double {
        for (;;) {
          t += gap(rng);
          if (t >= total) return -1.0;
          double keep = u01(rng);
          if (keep * max_rate < sched.rate_at(t)) return t;
        }
      };

      double at = next_arrival();
      size_t phase = 0;
      while (at >= 0.0 && !stop_.load()) {
        update_probe_rate();
        TimePoint due = start + std::chrono::duration_cast<Duration>(std::chrono::duration<double>(at));
        TimePoint now = Clock::now();
        if (due > now) {
          std::this_thread::sleep_until(std::min(due, now + kMaxSleep));
          continue;
        }
        // If we fell behind, overdue arrivals go out back to back; their
        // latency still counts from `due`.
        // Use the scheduled arrival, not today's dispatch time: a late client
        // must not move old requests into the next policy's measurements.
        while (phase < cfg_.policy_phases.size() && cfg_.policy_phases[phase].start_s <= at) {
          for (auto* router : routers_) router->set_policy(cfg_.policy_phases[phase].policy);
          update_probe_rate();
          ++phase;
        }
        const size_t owner = routers_.size() == 1 ? 0 : client(clients);
        dispatch_one(start, due, costs.sample(), owner);
        at = next_arrival();
      }
      // Hold until the schedule's end so duration/achieved_qps cover all of it.
      while (!stop_.load() && Clock::now() < end) {
        update_probe_rate();
        std::this_thread::sleep_until(std::min(end, Clock::now() + kMaxSleep));
      }
      if (router_.config().yarp_poll_ms == 0)
        for (auto* router : routers_) router->on_rate(0);
    }

    void Run::dispatch_one(TimePoint start, TimePoint scheduled, uint64_t cost, size_t logical_client) {
      auto& router = *routers_[logical_client];
      TimePoint dispatched = Clock::now();
      lb::SelectionInfo selection;
      int s = dispatched < scheduled + cfg_.request_timeout
          ? router.route(cfg_.routing_diagnostics ? &selection : nullptr) : -1;
      std::vector<Completion> done;
      {
        std::lock_guard<std::mutex> lk(mu_);
        TimePoint now = Clock::now();
        size_t idx = records_.size();
        RequestRecord rec;
        rec.id = idx;
        rec.scheduled_us = std::chrono::duration_cast<std::chrono::microseconds>(scheduled - start).count();
        rec.server = (s >= 0 && static_cast<size_t>(s) < conns_.size()) ? s : -1;
        rec.cost = cost;
        rec.policy = router.policy_name();
        rec.logical_client = cfg_.logical_client_offset + static_cast<int>(logical_client);
        rec.selection = std::move(selection);
        rec.dispatch_us = std::chrono::duration_cast<std::chrono::microseconds>(dispatched - start).count();
        rec.status = dispatched >= scheduled + cfg_.request_timeout ? kStatusTimeout : kStatusDropped;
        rec.latency_us = rec.status == kStatusTimeout ? us_between(scheduled, now) : 0;
        records_.push_back(std::move(rec));
        const auto& record = records_.back();
        if (record.server < 0) return;

        ServerConn& c = conns_[s];
        if (max_outstanding_ && c.pending.size() >= max_outstanding_) return;   // dropped

        // on_send under mu_ guarantees it precedes this request's on_complete.
        router.on_send(s);
        if (!c.conn) {
          // Connection is down: fail fast so the router sees the error now.
          RequestRecord& r = records_[idx];
          r.status = kStatusError;
          r.latency_us = us_between(scheduled, now);
          done.push_back({s, r.latency_us, false, 0, 0, 0, r.policy, logical_client});
          connect_cv_.notify_all();
        } else {
          records_[idx].status = kStatusError;   // overwritten on completion
          c.pending.emplace(idx, Pending{idx, scheduled, scheduled + cfg_.request_timeout, dispatched});
          ++total_pending_;
          wire::append_frame(c.out, wire::make_query(idx, cost));
          flush(s, now, done);
        }
      }
      finish(done);
    }

    void Run::io_loop() {
      // Timeout detection granularity: a small fraction of the timeout, at most 5 ms.
      auto tick = std::chrono::duration_cast<std::chrono::milliseconds>(cfg_.request_timeout / 20).count();
      int tick_ms = static_cast<int>(std::max<int64_t>(1, std::min<int64_t>(5, tick)));

      epoll_event evs[64];
      for (;;) {
        int nev = ::epoll_wait(epfd_, evs, 64, tick_ms);
        if (nev < 0) {
          if (errno != EINTR) std::this_thread::sleep_for(std::chrono::milliseconds(tick_ms));
          nev = 0;
        }

        std::vector<Completion> done;
        bool exit_now = false;
        {
          std::lock_guard<std::mutex> lk(mu_);
          TimePoint now = Clock::now();
          for (int i = 0; i < nev; ++i) {
            uint64_t tg = evs[i].data.u64;
            if (tg == kWakeTag) {
              uint64_t junk;
              while (::read(evfd_, &junk, sizeof(junk)) > 0) {}
              continue;
            }
            size_t s = static_cast<uint32_t>(tg);
            uint32_t gen = static_cast<uint32_t>(tg >> 32);
            if (s >= conns_.size()) continue;
            ServerConn& c = conns_[s];
            if (!c.conn || c.gen != gen) continue;   // event for an already-closed socket
            if (evs[i].events & (EPOLLIN | EPOLLHUP | EPOLLERR)) handle_readable(s, now, done);
            if (c.conn && c.gen == gen && (evs[i].events & EPOLLOUT)) flush(s, now, done);
          }
          expire(now, done);
          exit_now = dispatch_done_ && total_pending_ == 0;
        }
        finish(done);
        if (exit_now) return;
      }
    }

    void Run::connector_loop() {
      const auto& servers = router_.servers();
      std::unique_lock<std::mutex> lk(mu_);
      while (!shutting_down_) {
        TimePoint now = Clock::now();
        TimePoint wake_at = now + std::chrono::seconds(1);
        int due = -1;
        for (size_t s = 0; s < conns_.size(); ++s) {
          ServerConn& c = conns_[s];
          if (c.conn || !c.want_connect || c.connecting) continue;
          if (c.next_attempt <= now) { due = static_cast<int>(s); break; }
          wake_at = std::min(wake_at, c.next_attempt);
        }
        if (due < 0) {
          connect_cv_.wait_until(lk, wake_at);
          continue;
        }

        ServerConn& c = conns_[due];
        c.connecting = true;
        transport::Endpoint ep = servers[due].endpoint;
        lk.unlock();
        // Bounded, and aborted by cancel_fd_ at shutdown; never under mu_.
        auto conn = transport_->connect_timeout(ep, kConnectTimeoutMs, cancel_fd_);
        lk.lock();
        c.connecting = false;
        if (shutting_down_) break;   // conn (if any) is just closed
        if (conn && install(due, std::move(conn))) {
          // Backoff is kept: it's reset only once this connection proves
          // stable (see fail_connection), not merely because connect worked.
          c.want_connect = false;
        } else {
          c.backoff = std::min(kMaxBackoff, std::max(kMinBackoff, c.backoff * 2));
          c.next_attempt = Clock::now() + c.backoff;
        }
      }
    }

    bool Run::install(size_t s, std::unique_ptr<transport::Connection> conn) {
      int fd = conn->fd();
      int flags = ::fcntl(fd, F_GETFL, 0);
      if (flags < 0 || ::fcntl(fd, F_SETFL, flags | O_NONBLOCK) < 0) return false;

      ServerConn& c = conns_[s];
      epoll_event ev{};
      ev.events = EPOLLIN;
      ev.data.u64 = tag(c.gen, s);
      if (::epoll_ctl(epfd_, EPOLL_CTL_ADD, fd, &ev) < 0) return false;

      c.conn = std::move(conn);
      c.connected_at = Clock::now();
      c.replies = 0;
      c.epollout = false;
      c.out.clear();
      c.out_off = 0;
      c.in.clear();
      c.in_off = 0;
      return true;
    }

    void Run::schedule_reconnect(ServerConn& c, TimePoint now) {
      c.want_connect = true;
      if (c.backoff == Duration::zero()) c.backoff = kMinBackoff;
      c.next_attempt = now + c.backoff;
      connect_cv_.notify_all();
    }

    void Run::fail_connection(size_t s, TimePoint now, std::vector<Completion>& done) {
      ServerConn& c = conns_[s];
      if (c.conn) {
        ::epoll_ctl(epfd_, EPOLL_CTL_DEL, c.conn->fd(), nullptr);
        c.conn.reset();
      }
      ++c.gen;
      c.epollout = false;
      c.out.clear();
      c.out_off = 0;
      c.in.clear();
      c.in_off = 0;
      while (!c.pending.empty()) complete(s, c.pending.begin(), kStatusError, now, done);

      // A connection that worked for a while (or answered something) and then
      // broke is retried right away. One that died straight after connecting
      // (peer accepts then closes: connection limit, crash loop) backs off like
      // a failed connect, or we'd spin connect -> EOF -> connect.
      c.want_connect = true;
      if (now - c.connected_at >= kStableAfter || c.replies > 0) {
        c.backoff = Duration::zero();
        c.next_attempt = now;
      } else {
        c.backoff = std::min(kMaxBackoff, std::max(kMinBackoff, c.backoff * 2));
        c.next_attempt = now + c.backoff;
      }
      connect_cv_.notify_all();
    }

    void Run::complete(size_t s, std::map<uint64_t, Pending>::iterator it, uint8_t status,
                       TimePoint now, std::vector<Completion>& done) {
      ServerConn& c = conns_[s];
      RequestRecord& r = records_[it->second.record];
      r.status = status;
      r.latency_us = us_between(it->second.scheduled, now);
      r.rpc_us = us_between(it->second.dispatched, now);
      done.push_back({static_cast<int>(s), r.latency_us, status == kStatusOk,
                     r.rpc_us, static_cast<double>(r.server_latency_us),
                     static_cast<double>(r.service_time_us), r.policy,
                     static_cast<size_t>(r.logical_client - cfg_.logical_client_offset)});
      c.pending.erase(it);
      --total_pending_;
    }

    void Run::flush(size_t s, TimePoint now, std::vector<Completion>& done) {
      ServerConn& c = conns_[s];
      while (c.out_off < c.out.size()) {
        ssize_t w = c.conn->send(c.out.data() + c.out_off, c.out.size() - c.out_off);
        if (w > 0) {
          c.out_off += static_cast<size_t>(w);
        } else if (w < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
          break;
        } else {
          fail_connection(s, now, done);
          return;
        }
      }
      if (c.out_off == c.out.size()) {
        c.out.clear();
        c.out_off = 0;
      } else if (c.out_off > (1u << 20)) {
        c.out.erase(c.out.begin(), c.out.begin() + static_cast<std::ptrdiff_t>(c.out_off));
        c.out_off = 0;
      }
      set_epollout(s, c.out_off < c.out.size());
    }

    void Run::set_epollout(size_t s, bool on) {
      ServerConn& c = conns_[s];
      if (!c.conn || c.epollout == on) return;
      epoll_event ev{};
      ev.events = EPOLLIN | (on ? EPOLLOUT : 0u);
      ev.data.u64 = tag(c.gen, s);
      if (::epoll_ctl(epfd_, EPOLL_CTL_MOD, c.conn->fd(), &ev) == 0) c.epollout = on;
    }

    void Run::handle_readable(size_t s, TimePoint now, std::vector<Completion>& done) {
      ServerConn& c = conns_[s];
      bool broken = false;
      uint8_t buf[kReadChunk];
      // Bounded so one busy connection can't starve the rest of the loop.
      for (int i = 0; i < 16; ++i) {
        ssize_t r = c.conn->recv(buf, sizeof(buf));
        if (r > 0) {
          c.in.insert(c.in.end(), buf, buf + r);
          if (static_cast<size_t>(r) < sizeof(buf)) break;
        } else if (r < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
          break;
        } else {
          broken = true;   // EOF or error; still process what already arrived
          break;
        }
      }

      for (;;) {
        wire::Frame f;
        size_t used = 0;
        auto pr = wire::try_parse_frame(c.in.data() + c.in_off, c.in.size() - c.in_off, f, used);
        if (pr == wire::ParseResult::NEED_MORE) break;
        if (pr == wire::ParseResult::MALFORMED) { broken = true; break; }
        c.in_off += used;
        handle_frame(s, f, now, done);
      }
      if (c.in_off == c.in.size()) {
        c.in.clear();
        c.in_off = 0;
      } else if (c.in_off > kReadChunk) {
        c.in.erase(c.in.begin(), c.in.begin() + static_cast<std::ptrdiff_t>(c.in_off));
        c.in_off = 0;
      }

      if (broken) fail_connection(s, now, done);
    }

    void Run::handle_frame(size_t s, const wire::Frame& f, TimePoint now,
                           std::vector<Completion>& done) {
      if (f.type != wire::MsgType::QUERY_RESP) return;   // not ours to handle
      ServerConn& c = conns_[s];
      ++c.replies;
      auto it = c.pending.find(f.request_id);
      if (it == c.pending.end()) return;   // late reply to a request that already timed out
      wire::QueryResp resp;
      bool decoded = wire::decode_payload(f.payload, resp);
      if (decoded) {
        auto& record = records_[it->second.record];
        record.server_latency_us = resp.server_latency_us;
        record.service_time_us = resp.service_time_us;
        record.rif_at_admission = resp.rif_at_admission;
      }
      bool ok = decoded && resp.status == wire::Status::OK;
      // Reading replies before the timeout sweep must not turn a late reply
      // into a success. Both paths use the same scheduled-arrival deadline.
      uint8_t status = now >= it->second.deadline ? kStatusTimeout : (ok ? kStatusOk : kStatusError);
      complete(s, it, status, now, done);
    }

    void Run::expire(TimePoint now, std::vector<Completion>& done) {
      for (size_t s = 0; s < conns_.size(); ++s) {
        auto& pending = conns_[s].pending;
        while (!pending.empty() && pending.begin()->second.deadline <= now) {
          complete(s, pending.begin(), kStatusTimeout, now, done);
        }
      }
    }

    void Run::finish(const std::vector<Completion>& done) {
      for (const auto& d : done)
        routers_[d.logical_client]->on_complete(
            d.server, d.latency_us, d.ok, d.rpc_us, d.server_us, d.service_us, d.policy);
    }

    void Run::wake() {
      uint64_t one = 1;
      ssize_t r = ::write(evfd_, &one, sizeof(one));
      (void)r;   // EAGAIN means a wake-up is already pending
    }

  }  // namespace

  Generator::Generator(GeneratorConfig cfg, lb::Router& router,
                       std::shared_ptr<transport::Transport> transport)
      : Generator(std::move(cfg), std::vector<lb::Router*>{&router}, std::move(transport)) {}

  Generator::Generator(GeneratorConfig cfg, std::vector<lb::Router*> routers,
                       std::shared_ptr<transport::Transport> transport)
      : cfg_(std::move(cfg)), routers_(std::move(routers)), transport_(std::move(transport)) {
    if (!transport_) throw std::invalid_argument("Generator: null transport");
    if (routers_.empty()) throw std::invalid_argument("Generator: no logical clients");
    for (const auto* router : routers_) {
      if (!router || router->servers().size() != routers_.front()->servers().size())
        throw std::invalid_argument("Generator: logical clients must use the same servers");
      for (size_t s = 0; s < router->servers().size(); ++s) {
        const auto& a = router->servers()[s].endpoint;
        const auto& b = routers_.front()->servers()[s].endpoint;
        if (a.host != b.host || a.port != b.port)
          throw std::invalid_argument("Generator: logical clients must use the same endpoints");
      }
    }
    if (cfg_.request_timeout <= Duration::zero()) {
      throw std::invalid_argument("Generator: request_timeout must be positive");
    }
  }

  Generator::~Generator() = default;

  Summary Generator::run() {
    Summary s;
    {
      Run r(cfg_, routers_, transport_, records_, stop_);
      s = r.execute();
    }
    if (!cfg_.out_csv.empty()) {
      std::cerr << "workload_generator: writing CSV (" << records_.size()
                << " rows) to " << cfg_.out_csv << std::endl;
      if (!write_csv(cfg_.out_csv, records_)) {
        throw std::runtime_error("workload_generator: failed to write " + cfg_.out_csv);
      }
      std::cerr << "workload_generator: CSV written: " << cfg_.out_csv << std::endl;
    }
    return s;
  }

  double percentile_sorted(const std::vector<double>& sorted, double q) {
    if (sorted.empty()) return 0.0;
    q = std::min(1.0, std::max(0.0, q));
    double rank = std::ceil(q * static_cast<double>(sorted.size()));
    size_t idx = static_cast<size_t>(std::max(1.0, rank)) - 1;
    return sorted[std::min(idx, sorted.size() - 1)];
  }

  Summary summarize(const std::vector<RequestRecord>& records, double duration_s) {
    Summary s;
    std::vector<double> lat;
    lat.reserve(records.size());
    double sum = 0.0;
    for (const auto& r : records) {
      switch (r.status) {
        case kStatusOk: ++s.ok; lat.push_back(r.latency_us); sum += r.latency_us; break;
        case kStatusError: ++s.errors; break;
        case kStatusTimeout: ++s.timeouts; break;
        default: ++s.dropped; break;
      }
    }
    s.sent = s.ok + s.errors + s.timeouts;
    std::sort(lat.begin(), lat.end());
    if (!lat.empty()) {
      s.mean_us = sum / static_cast<double>(lat.size());
      s.p50_us = percentile_sorted(lat, 0.50);
      s.p90_us = percentile_sorted(lat, 0.90);
      s.p99_us = percentile_sorted(lat, 0.99);
      s.p999_us = percentile_sorted(lat, 0.999);
    }
    s.duration_s = duration_s;
    s.wall_s = duration_s;
    s.achieved_qps = duration_s > 0.0 ? static_cast<double>(s.sent) / duration_s : 0.0;
    return s;
  }

  bool write_csv(const std::string& path, const std::vector<RequestRecord>& records) {
    const std::string temporary = path + ".tmp";
    std::ofstream out(temporary);
    if (!out) {
      std::cerr << "workload_generator: cannot open temporary CSV " << temporary << std::endl;
      return false;
    }
    out << "id,scheduled_us,server,cost,latency_us,status,policy,dispatch_us,rpc_us,"
           "server_latency_us,service_time_us,rif_at_admission,logical_client,"
           "local_rif,minimum_ties,previous_server,candidate_counts,"
           "rif_limit,infinite_limit,pool_occupancy,pool_fallback,selected_hot,"
           "selected_latency_us,selected_latency_stale,latency_rif_fallback,selected_probe_age_us,"
           "candidate_cache_rifs,candidate_cache_age_us,candidate_cache_age_upper_us,"
           "selected_cache_rif,selected_cache_age_us,selected_cache_age_upper_us,cache_fallback,"
           "selected_probe_uses,selected_probe_budget,pool_expired_total,"
           "wrr_selected_weight,wrr_selected_weight_share,wrr_weights_cv,"
           "wrr_telemetry_age_us,wrr_weight_report_age_us,wrr_static_fallback\n";
    out << std::fixed << std::setprecision(1);
    for (const auto& r : records) {
      out << r.id << ',' << r.scheduled_us << ',' << r.server << ',' << r.cost << ','
          << r.latency_us << ',' << static_cast<unsigned>(r.status) << ',' << r.policy << ','
          << r.dispatch_us << ',' << r.rpc_us << ',' << r.server_latency_us << ','
          << r.service_time_us << ',' << r.rif_at_admission << ',' << r.logical_client << ','
          << r.selection.local_rif << ',' << r.selection.minimum_ties << ','
          << r.selection.previous_server << ',';
      for (size_t i = 0; i < r.selection.candidates.size(); ++i) {
        if (i) out << ';';
        out << r.selection.candidates[i] << ':' << r.selection.counts[i];
      }
      out << ',' << r.selection.pool.rif_limit << ',' << r.selection.pool.infinite_limit << ','
          << r.selection.pool.occupancy << ',' << r.selection.pool.fallback << ','
          << r.selection.pool.selected_hot << ',' << r.selection.pool.selected_latency_us << ','
          << r.selection.pool.selected_latency_stale << ',' << r.selection.pool.latency_rif_fallback
          << ',' << r.selection.pool.selected_probe_age_us << ',';
      for (size_t i = 0; i < r.selection.cache_rifs.size(); ++i) {
        if (i) out << ';';
        out << r.selection.cache_rifs[i];
      }
      out << ',';
      for (size_t i = 0; i < r.selection.cache_age_us.size(); ++i) {
        if (i) out << ';';
        out << r.selection.cache_age_us[i];
      }
      out << ',';
      for (size_t i = 0; i < r.selection.cache_age_upper_us.size(); ++i) {
        if (i) out << ';';
        out << r.selection.cache_age_upper_us[i];
      }
      out << ',' << r.selection.selected_cache_rif << ',' << r.selection.selected_cache_age_us
          << ',' << r.selection.selected_cache_age_upper_us
          << ',' << r.selection.cache_fallback << ',' << r.selection.pool.selected_probe_uses
          << ',' << r.selection.pool.selected_probe_budget << ',' << r.selection.pool.expired_total
          << std::setprecision(6) << ',' << r.selection.wrr_selected_weight
          << ',' << r.selection.wrr_selected_weight_share << ',' << r.selection.wrr_weights_cv
          << ',' << r.selection.wrr_telemetry_age_us << ',' << r.selection.wrr_weight_report_age_us
          << ',' << r.selection.wrr_static_fallback << std::setprecision(1)
          << '\n';
    }
    out.close();
    if (!out) {
      std::cerr << "workload_generator: CSV write/close failed; incomplete output retained at "
                << temporary << std::endl;
      return false;
    }
    if (std::rename(temporary.c_str(), path.c_str()) != 0) {
      std::cerr << "workload_generator: cannot publish CSV " << path << ": "
                << std::strerror(errno) << "; temporary output retained at "
                << temporary << std::endl;
      return false;
    }
    return true;
  }

  void print_summary(std::ostream& os, const Summary& s) {
    std::ios::fmtflags flags = os.flags();
    std::streamsize prec = os.precision();
    os << std::fixed << std::setprecision(1);
    os << "requests   sent=" << s.sent << " ok=" << s.ok << " errors=" << s.errors
       << " timeouts=" << s.timeouts << " dropped=" << s.dropped << "\n";
    os << "duration   " << std::setprecision(3) << s.duration_s << " s arrivals ("
       << s.wall_s << " s incl. drain), achieved " << std::setprecision(1) << s.achieved_qps
       << " qps\n";
    os << "latency_us mean=" << s.mean_us << " p50=" << s.p50_us << " p90=" << s.p90_us
       << " p99=" << s.p99_us << " p99.9=" << s.p999_us << "  (ok requests only)\n";
    os << "probes     sent=" << s.probes_sent;
    if (s.sent > 0) {
      os << " (" << std::setprecision(2)
         << static_cast<double>(s.probes_sent) / static_cast<double>(s.sent) << " per query)";
    }
    os << "\n";
    os.flags(flags);
    os.precision(prec);
  }

}
