#include "config.h"
#include "rif_tracker.h"
#include "transport.h"
#include "wire.h"
#include "work.h"

#include <atomic>
#include <cerrno>
#include <chrono>
#include <cmath>
#include <condition_variable>
#include <csignal>
#include <cstring>
#include <deque>
#include <fstream>
#include <fcntl.h>
#include <iostream>
#include <limits>
#include <memory>
#include <mutex>
#include <netdb.h>
#include <poll.h>
#include <set>
#include <stdexcept>
#include <sys/socket.h>
#include <thread>
#include <vector>

namespace {
using Clock = std::chrono::steady_clock;
volatile std::sig_atomic_t stopping = 0;
void on_signal(int) { stopping = 1; }
uint64_t micros(Clock::duration d) {
  return std::chrono::duration_cast<std::chrono::microseconds>(d).count();
}

struct Options {
  std::string host = "127.0.0.1", port = "9000", metrics;
  unsigned workers = 1;
  uint64_t work_multiplier = 1;
  double allocation = 1, burst = 1;
  double antagonist_multiplier = 0;  // 0 keeps the protected allocation floor
  std::string antagonist_pattern = "exponential", antagonist_start_file;
  bool antagonist = false;
  bool retain_latency = false, work_conserving = false;
  uint64_t period_ms = 1000, on_ms = 1000, off_ms = 1000, seed = 1, history_ms = 100;
};

Options options(const config::Config& cfg) {
  const std::set<std::string> known = {"host", "port", "workers", "allocation", "burst",
      "antagonist", "antagonist_period_ms", "antagonist_on_ms", "antagonist_off_ms",
      "antagonist_multiplier", "antagonist_pattern", "antagonist_start_file",
      "seed", "metrics", "history_ms",
      "work_multiplier", "retain_latency", "work_conserving", "config", "help"};
  for (const auto& entry : cfg.values())
    if (!known.count(entry.first)) throw std::runtime_error("unknown option: " + entry.first);
  Options o;
  o.host = cfg.get_string("host", o.host);
  const auto port = cfg.get_int("port", 9000), workers = cfg.get_int("workers", 1);
  const auto period = cfg.get_int("antagonist-period-ms", 1000), seed = cfg.get_int("seed", 1);
  const auto history = cfg.get_int("history-ms", 100);
  const auto multiplier = cfg.get_int("work-multiplier", 1);
  if (multiplier < 1 || multiplier > 16)
    throw std::runtime_error("work-multiplier must be 1..16");
  o.work_multiplier = static_cast<uint64_t>(multiplier);
  const auto on_ms = cfg.get_int("antagonist-on-ms", period);
  const auto off_ms = cfg.get_int("antagonist-off-ms", period);
  if (port < 0 || port > 65535) throw std::runtime_error("port must be 0..65535");
  if (workers < 1 || workers > 4096) throw std::runtime_error("workers must be 1..4096");
  if (period < 1 || period > 86400000) throw std::runtime_error("antagonist-period-ms must be 1..86400000");
  if (on_ms < 1 || on_ms > 86400000 || off_ms < 1 || off_ms > 86400000)
    throw std::runtime_error("antagonist-on-ms and antagonist-off-ms must be 1..86400000");
  if (seed < 0) throw std::runtime_error("seed must be nonnegative");
  if (history < 1 || history > 86400000) throw std::runtime_error("history-ms must be 1..86400000");
  o.port = std::to_string(port);
  o.workers = static_cast<unsigned>(workers);
  o.allocation = cfg.get_double("allocation", 1);
  o.burst = cfg.get_double("burst", o.allocation);
  o.antagonist_multiplier = cfg.get_double("antagonist-multiplier", 0);
  o.antagonist_pattern = cfg.get_string("antagonist-pattern", "exponential");
  o.antagonist_start_file = cfg.get_string("antagonist-start-file");
  if (o.antagonist_multiplier != 0 && o.antagonist_multiplier < 1)
    throw std::runtime_error("antagonist-multiplier must be 0 (floor) or >= 1");
  if (o.allocation <= 0 || o.allocation > o.workers ||
      o.burst < o.allocation || o.burst > o.workers)
    throw std::runtime_error("require 0 < allocation <= burst <= workers");
  // Avoid sub-clock-resolution budgets and unrepresentably long sleep durations.
  if (o.allocation / o.workers < 0.000001)
    throw std::runtime_error("allocation/workers must be >= 0.000001");
  if (o.antagonist_multiplier > 0 && o.burst / o.antagonist_multiplier / o.workers < 0.000001)
    throw std::runtime_error("antagonist constrained capacity/workers must be >= 0.000001");
  o.antagonist = cfg.get_bool("antagonist", false);
  o.retain_latency = cfg.get_bool("retain-latency", false);
  o.work_conserving = cfg.get_bool("work-conserving", false);
  o.period_ms = period;
  o.on_ms = on_ms;
  o.off_ms = off_ms;
  o.seed = seed;
  o.history_ms = history;
  o.metrics = cfg.get_string("metrics");
  return o;
}

// Readers and admitted jobs share this socket; it closes when the last owner leaves.
struct Client {
  explicit Client(std::unique_ptr<transport::Connection> c) : connection(std::move(c)) {}
  std::unique_ptr<transport::Connection> connection;
  std::mutex send_mutex;  // Keep worker and probe replies from mixing their bytes.
  bool failed = false;
  std::atomic<bool> reader_done{false};

  void send(const wire::Frame& frame) {
    std::lock_guard<std::mutex> lock(send_mutex);
    if (failed) return;
    const auto bytes = wire::encode_frame(frame);
    const auto deadline = Clock::now() + std::chrono::milliseconds(100);
    size_t sent = 0;
    while (sent < bytes.size()) {
      if (Clock::now() >= deadline) break;
      const auto n = ::send(connection->fd(), bytes.data() + sent, bytes.size() - sent,
                            MSG_NOSIGNAL | MSG_DONTWAIT);
      if (n > 0) { sent += static_cast<size_t>(n); continue; }
      if (n < 0 && errno == EINTR) continue;
      if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
        pollfd fd{connection->fd(), POLLOUT, 0};
        const auto left = std::chrono::duration_cast<std::chrono::milliseconds>(
            deadline - Clock::now()).count();
        if (left > 0 && ::poll(&fd, 1, static_cast<int>(left)) >= 0) continue;
      }
      break;
    }
    if (sent == bytes.size()) return;
    failed = true;
    ::shutdown(connection->fd(), SHUT_RDWR);
  }
};

class Server {
 public:
  explicit Server(const Options& o)
      : options_(o), capacity_(o.allocation, o.burst, o.workers, o.antagonist,
                               o.period_ms, o.seed, o.on_ms, o.off_ms, o.antagonist_multiplier,
                               o.antagonist_pattern, Clock::now(), o.antagonist_start_file),
        tracker_(std::chrono::milliseconds(o.history_ms), o.retain_latency) {}
  ~Server() { stop(); }

  void run() {
    auto transport = transport::make_tcp();
    listener_ = transport->listen({options_.host, options_.port});
    if (!listener_) throw std::runtime_error("listen: " + std::string(std::strerror(errno)));
    const int flags = ::fcntl(listener_->fd(), F_GETFL, 0);
    if (flags < 0 || ::fcntl(listener_->fd(), F_SETFL, flags | O_NONBLOCK) < 0)
      throw std::runtime_error("cannot set nonblocking listener");
    if (!options_.metrics.empty()) {
      metrics_.exceptions(std::ios::badbit | std::ios::failbit);
      metrics_.open(options_.metrics);
      metrics_ << "elapsed_us,completed,cpu_us,rif,allocation,available\n";
      metrics_.flush();
    }
    for (unsigned i = 0; i < options_.workers; ++i)
      workers_.emplace_back([this, i] { worker(i); });

    sockaddr_storage address{};
    socklen_t len = sizeof(address);
    char host[NI_MAXHOST], port[NI_MAXSERV];
    if (::getsockname(listener_->fd(), reinterpret_cast<sockaddr*>(&address), &len) != 0 ||
        ::getnameinfo(reinterpret_cast<sockaddr*>(&address), len, host, sizeof(host),
                      port, sizeof(port), NI_NUMERICHOST | NI_NUMERICSERV) != 0)
      throw std::runtime_error("cannot get listening endpoint");
    std::cout << "READY backend_server " << host << ":" << port << std::endl;
    auto next_metrics = Clock::now() + std::chrono::milliseconds(250);
    while (!stopping) {
      if (wire::wait_readable(listener_->fd(), 25)) {
        auto connection = listener_->accept();
        if (!connection) {
          if (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK || errno == ECONNABORTED)
            continue;
          throw std::runtime_error("accept: " + std::string(std::strerror(errno)));
        }
        auto client = std::make_shared<Client>(std::move(connection));
        readers_.push_back({client, std::thread()});
        readers_.back().thread = std::thread([this, client] { read(client); });
      }
      reap();
      if (Clock::now() >= next_metrics) {
        write_metrics();
        next_metrics += std::chrono::milliseconds(250);
      }
    }
    stop();
    write_metrics();
    if (metrics_.is_open()) metrics_.close();
  }

 private:
  struct Job {
    std::shared_ptr<Client> client;
    uint64_t id, cost;
    Clock::time_point admitted;
    uint32_t rif;  // Saved at admission, not recomputed when this job starts or ends.
  };
  struct Reader {
    std::shared_ptr<Client> client;
    std::thread thread;
  };
  Options options_;
  Clock::time_point start_ = Clock::now();
  antagonist::Capacity capacity_;
  backend::RifTracker tracker_;
  backend::CpuPacer pacer_;
  // Lifetime totals: completed work and actual CPU time from worker threads only.
  std::atomic<uint64_t> completed_{0}, cpu_ns_{0};
  std::unique_ptr<transport::Listener> listener_;
  std::vector<Reader> readers_;
  std::vector<std::thread> workers_;
  std::deque<Job> queue_;
  std::mutex queue_mutex_;
  std::condition_variable queue_cv_;
  bool draining_ = false;
  std::ofstream metrics_;

  wire::TelemetryResp telemetry() {
    return {completed_.load(), cpu_ns_.load() / 1000, micros(Clock::now() - start_),
            tracker_.probe().rif, static_cast<uint32_t>(std::llround(options_.allocation * 1000000))};
  }

  void write_metrics() {
    if (!metrics_.is_open()) return;
    const auto t = telemetry();
    metrics_ << t.elapsed_us << ',' << t.completed << ',' << t.cpu_us << ',' << t.rif
             << ',' << options_.allocation << ',' << capacity_.available() << '\n';
    metrics_.flush();
  }

  void read(const std::shared_ptr<Client>& client) {
    wire::Frame frame;
    while (wire::recv_frame(*client->connection, frame)) {
      if (frame.type == wire::MsgType::QUERY) {
        wire::Query q;
        if (!wire::decode_payload(frame.payload, q)) break;
        if (q.cost > std::numeric_limits<uint64_t>::max() / options_.work_multiplier) {
          std::cerr << "backend_server: multiplied query cost exceeds uint64 range\n";
          client->send(wire::make_query_resp(frame.request_id, wire::Status::ERROR, 0, 0, 0));
          continue;
        }
        {
          std::lock_guard<std::mutex> lock(queue_mutex_);
          queue_.push_back({client, frame.request_id, q.cost * options_.work_multiplier,
                            Clock::now(), tracker_.admit()});
        }
        queue_cv_.notify_one();
      } else if (frame.type == wire::MsgType::PROBE && frame.payload.empty()) {
        // The reader answers directly; a probe never joins the work queue or RIF.
        const auto p = tracker_.probe();
        client->send(wire::make_probe_resp(frame.request_id, p.rif, p.latency_us, p.latency_stale));
      } else if (frame.type == wire::MsgType::HEALTH && frame.payload.empty()) {
        client->send(wire::make_health_resp(frame.request_id, true));
      } else if (frame.type == wire::MsgType::TELEMETRY && frame.payload.empty()) {
        client->send(wire::make_telemetry_resp(frame.request_id, telemetry()));
      } else {
        break;
      }
    }
    // Keep the socket alive for admitted jobs, including after a peer half-close.
    client->reader_done.store(true);
  }

  void worker(unsigned index) {
    uint64_t checkpoint = backend::thread_cpu_ns(), hash = options_.seed + index + 1;
    for (;;) {
      Job job;
      {
        std::unique_lock<std::mutex> lock(queue_mutex_);
        queue_cv_.wait(lock, [this] { return draining_ || !queue_.empty(); });
        if (queue_.empty()) break;
        job = std::move(queue_.front());
        queue_.pop_front();
      }
      const auto began = Clock::now();
      backend::run_work(job.cost, capacity_, cpu_ns_, checkpoint, hash,
                        options_.work_conserving ? &pacer_ : nullptr);
      const auto end = Clock::now();
      // Both include pacing sleeps; only application latency includes queue waiting.
      const auto latency = micros(end - job.admitted), service = micros(end - began);
      // Work is finished even if sending the reply later fails.
      tracker_.complete(job.rif, latency, end);
      completed_.fetch_add(1);
      backend::account_cpu(cpu_ns_, checkpoint);
      job.client->send(wire::make_query_resp(job.id, wire::Status::OK, latency, job.rif, service));
      backend::account_cpu(cpu_ns_, checkpoint);
    }
    backend::account_cpu(cpu_ns_, checkpoint);
  }

  void reap() {
    for (auto it = readers_.begin(); it != readers_.end();) {
      if (it->client->reader_done.load()) {
        if (it->thread.joinable()) it->thread.join();
        // Drop the reader's ownership; any queued/running jobs still own their socket.
        it = readers_.erase(it);
      } else {
        ++it;
      }
    }
  }

  void stop() {
    if (listener_) { listener_->close(); listener_.reset(); }
    // Stop reads, not writes: already admitted jobs can still send their replies.
    for (auto& reader : readers_)
      ::shutdown(reader.client->connection->fd(), SHUT_RD);
    for (auto& reader : readers_)
      if (reader.thread.joinable()) reader.thread.join();
    readers_.clear();
    // No reader can add jobs now; workers finish the remaining queue before exiting.
    {
      std::lock_guard<std::mutex> lock(queue_mutex_);
      draining_ = true;
    }
    queue_cv_.notify_all();
    for (auto& worker : workers_)
      if (worker.joinable()) worker.join();
    workers_.clear();
  }
};
}

int main(int argc, char** argv) {
  try {
    config::Config cfg;
    if (!cfg.parse_args(argc, argv).empty()) throw std::runtime_error("unexpected positional argument");
    if (cfg.has("config")) cfg.load_file(cfg.get_string("config"));
    if (cfg.get_bool("help", false)) {
      std::cout << "usage: backend_server --host 127.0.0.1 --port 9000 --workers 1 "
                   "--allocation .25 --burst .5 --antagonist true "
                   "--antagonist-period-ms 1000 [--antagonist-on-ms 1000 --antagonist-off-ms 1000] "
                   "[--antagonist-multiplier 0 (floor) or >=1 (burst/multiplier)] "
                   "[--antagonist-pattern exponential|periodic|taper|ramp|poisson] "
                   "[--work-multiplier 1 (slow servers use 2)] "
                   "[--retain-latency true --work-conserving true] "
                   "--seed 1 --history-ms 100 --metrics backend.csv\n"
                   "Also accepts --key=value and --config PATH (key=value file).\n";
      return 0;
    }
    const auto o = options(cfg);
    std::signal(SIGINT, on_signal);
    std::signal(SIGTERM, on_signal);
    Server server(o);
    server.run();
    return 0;
  } catch (const std::exception& e) {
    std::cerr << "backend_server: " << e.what() << '\n';
    return 1;
  }
}