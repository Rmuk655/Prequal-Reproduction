#include "probe_manager.h"

#include <algorithm>
#include <atomic>
#include <cerrno>
#include <cmath>
#include <condition_variable>
#include <cstring>
#include <mutex>
#include <random>
#include <thread>
#include <utility>

#include <poll.h>
#include <sys/eventfd.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <unistd.h>

#include "candidate_selection.h"
#include "wire.h"

/*
 * Layout: servers are split across W worker threads (server s belongs to
 * worker s % W). Each worker owns the probe connections of its servers and runs
 * a small poll() loop over them plus an eventfd used as a doorbell. on_query()
 * only pushes server indices onto the owning worker's queue and rings its
 * doorbell, so the query path never touches a socket.
 *
 * Several probes may be outstanding on one connection at once; replies are
 * matched by request_id, and ids come from one monotonic counter, so a reply
 * that arrives after its probe timed out can never be mistaken for another
 * probe's: it is simply dropped and the connection kept.
 *
 * Connects are bounded by probe_timeout (Transport::connect_timeout) and are
 * cancelled by stop() through `stop_fd`, so a host that silently drops SYNs
 * stalls its worker for at most one probe_timeout per backoff period instead
 * of the kernel's ~2 minute SYN retry, and never blocks shutdown.
 */

namespace lb {

  namespace {

    constexpr size_t kMaxWorkers = 4;
    constexpr size_t kMaxQueuePerWorker = 4096;   // beyond this, probes are dropped (counted failed)
    constexpr size_t kReadChunk = 4096;
    constexpr auto kMinBackoff = std::chrono::milliseconds(10);
    constexpr auto kMaxBackoff = std::chrono::seconds(1);

    int64_t to_ns(clock_utils::TimePoint t) {
      return std::chrono::duration_cast<std::chrono::nanoseconds>(t.time_since_epoch()).count();
    }

    clock_utils::TimePoint from_ns(int64_t ns) {
      return clock_utils::TimePoint(
          std::chrono::duration_cast<clock_utils::Duration>(std::chrono::nanoseconds(ns)));
    }

    // Milliseconds until `t` for poll(), rounded up so we don't spin just before a deadline.
    int ms_until(clock_utils::TimePoint t, clock_utils::TimePoint now) {
      if (t <= now) return 0;
      auto us = std::chrono::duration_cast<std::chrono::microseconds>(t - now).count();
      int64_t ms = (us + 999) / 1000;
      return static_cast<int>(std::min<int64_t>(ms, 60'000));
    }

  }  // namespace

  struct ProbeManager::Impl {
    struct Pending {
      uint64_t id;
      clock_utils::TimePoint deadline;
      clock_utils::TimePoint sent;
    };

    // One per server, owned (and only touched) by its worker thread.
    struct ServerConn {
      int server = -1;
      std::unique_ptr<transport::Connection> conn;
      std::vector<uint8_t> rbuf;
      std::vector<Pending> pending;
      clock_utils::TimePoint next_connect{};       // backoff gate for reconnects
      clock_utils::Duration backoff = kMinBackoff;
    };

    struct Worker {
      size_t index = 0;
      std::vector<ServerConn> conns;   // conns[local] serves server local * W + index
      std::mutex mu;                   // guards queue
      std::vector<int> queue;
      int wake_fd = -1;                // eventfd doorbell
      std::atomic<bool> signaled{false};
      std::mt19937_64 rng;             // idle-probe target choice (worker 0 only)
      std::thread thread;

      ~Worker() {
        if (wake_fd >= 0) ::close(wake_fd);
      }
    };

    std::vector<transport::Endpoint> endpoints;
    std::shared_ptr<transport::Transport> transport;
    ProbePool& pool;
    ProbeParams params;

    // Lifecycle: life_mu serialises start/stop; mu guards running + workers
    // against on_query, plus the per-query RNG and fractional accumulator.
    std::mutex life_mu;
    std::mutex mu;
    bool running = false;
    std::atomic<bool> stopping{false};
    int stop_fd = -1;                  // eventfd, readable once stop() begins; cancels connects
    std::vector<std::unique_ptr<Worker>> workers;
    std::mt19937_64 rng;
    double probe_acc = 0.0;

    std::atomic<int64_t> last_query_ns{0};
    std::atomic<uint64_t> next_id{1};

    std::atomic<uint64_t> sent{0};
    std::atomic<uint64_t> received{0};
    std::atomic<uint64_t> failed{0};

    Impl(const std::vector<ServerInfo>& servers,
         std::shared_ptr<transport::Transport> t, ProbePool& p, ProbeParams prm)
        : transport(std::move(t)), pool(p), params(prm),
          rng(derive_seed(prm.seed, seed_stream::kProbeTargets)) {
      endpoints.reserve(servers.size());
      for (const auto& s : servers) endpoints.push_back(s.endpoint);
    }

    ~Impl() {
      if (stop_fd >= 0) ::close(stop_fd);
    }

    size_t num_workers() const { return workers.size(); }

    // ---- query side (any thread) ----

    // Caller holds mu (so `workers` is stable and running).
    void enqueue_locked(int server) {
      size_t w = static_cast<size_t>(server) % workers.size();
      enqueue_to(*workers[w], server);
    }

    void enqueue_to(Worker& w, int server) {
      {
        std::lock_guard<std::mutex> lk(w.mu);
        if (w.queue.size() >= kMaxQueuePerWorker) {
          failed.fetch_add(1, std::memory_order_relaxed);
          return;
        }
        w.queue.push_back(server);
      }
      ring(w);
    }

    // eventfd write is a non-blocking local syscall, not network I/O; skip it if
    // the worker hasn't consumed the previous ring yet.
    static void ring(Worker& w) {
      if (w.signaled.exchange(true, std::memory_order_acq_rel)) return;
      uint64_t one = 1;
      ssize_t r = ::write(w.wake_fd, &one, sizeof(one));
      (void)r;   // EAGAIN means the counter is already non-zero, which is fine
    }

    void on_query() {
      last_query_ns.store(to_ns(clock_utils::now()), std::memory_order_relaxed);
      if (endpoints.empty()) return;

      std::lock_guard<std::mutex> lk(mu);
      if (!running) return;   // not started: drop rather than queue stale probes
      // Clamp: more than n probes per query can't be sent (targets are distinct)
      // and a non-finite rate would poison the accumulator and the size_t cast.
      double rate = params.r_probe;
      if (std::isnan(rate) || rate < 0.0) rate = 0.0;
      rate = std::min(rate, static_cast<double>(endpoints.size()));   // also caps +inf
      probe_acc += rate;
      double whole = std::floor(probe_acc);
      probe_acc -= whole;
      size_t k = static_cast<size_t>(whole);
      if (k == 0) return;
      for (size_t idx : sample_without_replacement(endpoints.size(), k, rng))
        enqueue_locked(static_cast<int>(idx));
    }

    // ---- worker side ----

    void fail_pending(ServerConn& sc) {
      if (!sc.pending.empty())
        failed.fetch_add(sc.pending.size(), std::memory_order_relaxed);
      sc.pending.clear();
    }

    // Drop the connection and everything outstanding on it. Only for a broken
    // stream (EOF, I/O error, malformed or unexpected frame), not for timeouts.
    void reset(ServerConn& sc) {
      fail_pending(sc);
      if (sc.conn) sc.conn->close();
      sc.conn.reset();
      sc.rbuf.clear();
    }

    bool ensure_connected(ServerConn& sc, clock_utils::TimePoint now) {
      if (sc.conn) return true;
      if (now < sc.next_connect) return false;
      // Bounded and cancellable; see the comment at the top of the file.
      auto ms = std::chrono::duration_cast<std::chrono::milliseconds>(params.probe_timeout).count();
      int timeout_ms = static_cast<int>(std::max<int64_t>(1, std::min<int64_t>(ms, 60'000)));
      sc.conn = transport ? transport->connect_timeout(endpoints[sc.server], timeout_ms, stop_fd)
                          : nullptr;
      if (!sc.conn) {
        sc.next_connect = clock_utils::now() + sc.backoff;
        sc.backoff = std::min(sc.backoff * 2, params.max_backoff);
        return false;
      }
      sc.backoff = params.min_backoff;
      // Bound a send to a backend that has stopped reading, so the worker
      // can't wedge on it (and stop() can't hang on it).
      auto us = std::chrono::duration_cast<std::chrono::microseconds>(params.probe_timeout).count();
      if (us <= 0) us = 1000;
      timeval tv;
      tv.tv_sec = static_cast<time_t>(us / 1'000'000);
      tv.tv_usec = static_cast<suseconds_t>(us % 1'000'000);
      ::setsockopt(sc.conn->fd(), SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
      return true;
    }

    void send_probe(ServerConn& sc) {
      auto now = clock_utils::now();
      if (!ensure_connected(sc, now)) {
        failed.fetch_add(1, std::memory_order_relaxed);
        return;
      }
      uint64_t id = next_id.fetch_add(1, std::memory_order_relaxed);
      if (!wire::send_frame(*sc.conn, wire::make_probe(id))) {
        failed.fetch_add(1, std::memory_order_relaxed);
        reset(sc);
        return;
      }
      sent.fetch_add(1, std::memory_order_relaxed);
      const auto t = clock_utils::now();
      sc.pending.push_back({id, t + params.probe_timeout, t});
    }

    void handle_frame(ServerConn& sc, const wire::Frame& f) {
      if (f.type != wire::MsgType::PROBE_RESP) {
        // Not something a backend sends on a probe connection: the stream can't
        // be trusted any more.
        reset(sc);
        return;
      }
      auto it = std::find_if(sc.pending.begin(), sc.pending.end(),
                             [&](const Pending& p) { return p.id == f.request_id; });
      if (it == sc.pending.end()) return;   // late reply to a probe that already timed out
      const clock_utils::TimePoint sent_at = it->sent;
      sc.pending.erase(it);
      wire::ProbeResp r;
      if (!wire::decode_payload(f.payload, r)) {
        failed.fetch_add(1, std::memory_order_relaxed);
        reset(sc);
        return;
      }
      Probe p;
      p.server = sc.server;
      p.rif = r.rif;
      p.latency_us = static_cast<double>(r.latency_us);
      p.latency_stale = r.latency_stale;
      p.received = clock_utils::now();   // receipt time, per the paper
      // Skip probes without a latency estimate yet (latency_stale && latency_us == 0):
      // HCL uses that pair to fall back to RIF ordering.
      if (params.add_rtt && !(p.latency_stale && p.latency_us == 0))
        p.latency_us += static_cast<double>(
            std::chrono::duration_cast<std::chrono::microseconds>(p.received - sent_at).count());
      pool.add(p);
      received.fetch_add(1, std::memory_order_relaxed);
    }

    // poll() said readable: one recv() won't block. Parse whatever is complete.
    void handle_readable(ServerConn& sc) {
      uint8_t buf[kReadChunk];
      ssize_t n = sc.conn->recv(buf, sizeof(buf));
      if (n <= 0) {   // EOF or error
        reset(sc);
        return;
      }
      sc.rbuf.insert(sc.rbuf.end(), buf, buf + n);

      size_t used = 0;
      while (sc.conn) {
        wire::Frame f;
        size_t consumed = 0;
        auto res = wire::try_parse_frame(sc.rbuf.data() + used, sc.rbuf.size() - used, f, consumed);
        if (res == wire::ParseResult::NEED_MORE) break;
        if (res == wire::ParseResult::MALFORMED) {
          reset(sc);
          return;
        }
        used += consumed;
        handle_frame(sc, f);   // may reset(sc), which also clears rbuf
      }
      if (sc.conn && used > 0)
        sc.rbuf.erase(sc.rbuf.begin(), sc.rbuf.begin() + static_cast<std::ptrdiff_t>(used));
    }

    // A slow reply fails only its own probe. The connection and the other
    // pipelined probes on it stay: under load, tearing everything down on one
    // timeout would discard exactly the signal Prequal needs most.
    void expire_pending(ServerConn& sc, clock_utils::TimePoint now) {
      auto expired = [now](const Pending& p) { return p.deadline <= now; };
      auto it = std::remove_if(sc.pending.begin(), sc.pending.end(), expired);
      size_t n = static_cast<size_t>(sc.pending.end() - it);
      if (n == 0) return;
      sc.pending.erase(it, sc.pending.end());
      failed.fetch_add(n, std::memory_order_relaxed);
    }

    // Worker 0 only: probe one random server per idle interval while no queries arrive.
    void idle_tick(Worker& self, clock_utils::TimePoint now, clock_utils::TimePoint& last_idle,
                   clock_utils::TimePoint& next_wake) {
      auto interval = params.idle_probe_interval;
      if (interval <= clock_utils::Duration::zero() || endpoints.empty()) return;
      auto last_q = from_ns(last_query_ns.load(std::memory_order_relaxed));
      auto due = std::max(last_q, last_idle) + interval;
      if (now >= due) {
        std::uniform_int_distribution<size_t> pick(0, endpoints.size() - 1);
        int server = static_cast<int>(pick(self.rng));
        enqueue_to(*workers[static_cast<size_t>(server) % workers.size()], server);
        last_idle = now;
        due = now + interval;
      }
      next_wake = std::min(next_wake, due);
    }

    void run_worker(Worker& self) {
      const size_t W = workers.size();
      clock_utils::TimePoint last_idle = clock_utils::now();
      std::vector<pollfd> fds;
      std::vector<ServerConn*> fd_owner;
      std::vector<int> batch;

      while (!stopping.load(std::memory_order_acquire)) {
        auto now = clock_utils::now();
        auto next_wake = clock_utils::TimePoint::max();
        for (auto& sc : self.conns)
          for (const auto& p : sc.pending) next_wake = std::min(next_wake, p.deadline);
        if (self.index == 0) idle_tick(self, now, last_idle, next_wake);

        fds.clear();
        fd_owner.clear();
        fds.push_back({self.wake_fd, POLLIN, 0});
        fd_owner.push_back(nullptr);
        // Watch every open connection, not only ones with pending probes, so a
        // peer close is noticed promptly instead of on the next send.
        for (auto& sc : self.conns) {
          if (!sc.conn) continue;
          fds.push_back({sc.conn->fd(), POLLIN, 0});
          fd_owner.push_back(&sc);
        }

        int timeout = next_wake == clock_utils::TimePoint::max() ? -1 : ms_until(next_wake, now);
        int rc = ::poll(fds.data(), fds.size(), timeout);
        if (rc < 0 && errno != EINTR) {
          // Shouldn't happen; avoid a hot loop if it does.
          std::this_thread::sleep_for(std::chrono::milliseconds(1));
        }
        if (stopping.load(std::memory_order_acquire)) break;

        if (rc > 0) {
          if (fds[0].revents & POLLIN) {
            uint64_t v;
            ssize_t r = ::read(self.wake_fd, &v, sizeof(v));
            (void)r;
          }
          for (size_t i = 1; i < fds.size(); ++i) {
            if (!fds[i].revents) continue;
            ServerConn& sc = *fd_owner[i];
            if (!sc.conn) continue;
            if (fds[i].revents & (POLLIN | POLLHUP | POLLERR)) handle_readable(sc);
            else reset(sc);   // POLLNVAL
          }
        }

        // Expire only after reading whatever has arrived, so a reply that came
        // in while this thread was busy (e.g. in a bounded connect) still counts.
        now = clock_utils::now();
        for (auto& sc : self.conns) expire_pending(sc, now);

        // Clear the doorbell flag before draining so a concurrent enqueue re-rings.
        self.signaled.store(false, std::memory_order_release);
        batch.clear();
        {
          std::lock_guard<std::mutex> lk(self.mu);
          batch.swap(self.queue);
        }
        for (int server : batch) {
          if (stopping.load(std::memory_order_acquire)) break;
          size_t local = static_cast<size_t>(server) / W;
          if (local < self.conns.size()) send_probe(self.conns[local]);
        }
      }

      // Shutdown: outstanding probes will never be answered.
      for (auto& sc : self.conns) reset(sc);
    }

    void start() {
      std::lock_guard<std::mutex> life(life_mu);
      {
        std::lock_guard<std::mutex> lk(mu);
        if (running) return;
      }
      stopping.store(false, std::memory_order_release);
      last_query_ns.store(to_ns(clock_utils::now()), std::memory_order_relaxed);

      size_t n = endpoints.size();
      size_t W = std::max<size_t>(1, std::min(kMaxWorkers, n));
      std::vector<std::unique_ptr<Worker>> ws;
      for (size_t w = 0; w < W; ++w) {
        auto wk = std::make_unique<Worker>();
        wk->index = w;
        wk->rng.seed(derive_seed(params.seed, seed_stream::kProbeIdle + w));
        wk->wake_fd = ::eventfd(0, EFD_NONBLOCK | EFD_CLOEXEC);
        for (size_t s = w; s < n; s += W) {
          ServerConn sc;
          sc.server = static_cast<int>(s);
          sc.backoff = params.min_backoff;
          wk->conns.push_back(std::move(sc));
        }
        ws.push_back(std::move(wk));
      }
      if (stop_fd < 0) stop_fd = ::eventfd(0, EFD_NONBLOCK | EFD_CLOEXEC);
      // eventfd failure (fd exhaustion) leaves the prober off rather than half-running.
      if (stop_fd < 0) return;
      for (auto& wk : ws)
        if (wk->wake_fd < 0) return;
      // Re-arm after a previous stop(): drain the counter so connects aren't cancelled.
      uint64_t junk;
      while (::read(stop_fd, &junk, sizeof(junk)) > 0) {}

      std::lock_guard<std::mutex> lk(mu);
      workers = std::move(ws);
      // Threads read `workers` (idle_tick); it isn't modified again until they are joined.
      for (auto& wk : workers) {
        Worker* wp = wk.get();
        wk->thread = std::thread([this, wp] { run_worker(*wp); });
      }
      running = true;
    }

    void stop() {
      std::lock_guard<std::mutex> life(life_mu);
      {
        std::lock_guard<std::mutex> lk(mu);
        if (!running) return;
        running = false;   // on_query stops touching `workers` from here on
      }
      stopping.store(true, std::memory_order_release);
      uint64_t one = 1;
      ssize_t wr = ::write(stop_fd, &one, sizeof(one));   // aborts any connect in progress
      (void)wr;
      for (auto& wk : workers) {
        wk->signaled.store(false, std::memory_order_relaxed);
        ring(*wk);
      }
      for (auto& wk : workers)
        if (wk->thread.joinable()) wk->thread.join();
      std::lock_guard<std::mutex> lk(mu);
      workers.clear();
      probe_acc = 0.0;
    }
  };

  ProbeManager::ProbeManager(const std::vector<ServerInfo>& servers,
                             std::shared_ptr<transport::Transport> transport,
                             ProbePool& pool,
                             ProbeParams params)
      : impl_(std::make_unique<Impl>(servers, std::move(transport), pool, params)) {}

  ProbeManager::~ProbeManager() { stop(); }

  void ProbeManager::start() { impl_->start(); }
  void ProbeManager::stop() { impl_->stop(); }

  bool ProbeManager::running() const {
    std::lock_guard<std::mutex> lk(impl_->mu);
    return impl_->running;
  }

  void ProbeManager::on_query() { impl_->on_query(); }

  uint64_t ProbeManager::probes_sent() const { return impl_->sent.load(std::memory_order_relaxed); }
  uint64_t ProbeManager::probes_received() const { return impl_->received.load(std::memory_order_relaxed); }
  uint64_t ProbeManager::probes_failed() const { return impl_->failed.load(std::memory_order_relaxed); }

  ProbeStats ProbeManager::stats() const {
    ProbeStats s;
    s.sent = probes_sent();
    s.received = probes_received();
    s.failed = probes_failed();
    return s;
  }

  const ProbeParams& ProbeManager::params() const { return impl_->params; }

}
