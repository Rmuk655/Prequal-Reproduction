#include "server_state.h"

#include <atomic>
#include <mutex>

namespace lb {

  // Counters are lock-free atomics because they're touched on every send and
  // completion. The latency average and health state change together, so they
  // share a small per-server mutex; `healthy` is mirrored in an atomic so the
  // common "is it healthy?" check never takes the lock.
  struct ServerState::Slot {
    std::atomic<int64_t> rif{0};
    std::atomic<uint64_t> successes{0};
    std::atomic<uint64_t> errors{0};
    std::atomic<bool> healthy{true};

    mutable std::mutex mu;
    double ewma_us = 0.0;           // guarded by mu
    bool has_latency = false;       // guarded by mu
    int consecutive_errors = 0;     // guarded by mu
    clock_utils::TimePoint unhealthy_since{};   // guarded by mu
  };

  ServerState::ServerState(size_t num_servers, ServerStateParams params)
      : n_(num_servers), params_(params), slots_(new Slot[num_servers]) {}

  ServerState::~ServerState() = default;

  size_t ServerState::size() const { return n_; }

  const ServerStateParams& ServerState::params() const { return params_; }

  namespace {
    // Out-of-range indices are ignored by mutators and read as zero/false, so a
    // stray -1 from a policy can't corrupt memory.
    bool in_range(int server, size_t n) {
      return server >= 0 && static_cast<size_t>(server) < n;
    }
  }

  void ServerState::on_send(int server) {
    if (!in_range(server, n_)) return;
    Slot& s = slots_[static_cast<size_t>(server)];
    s.rif.fetch_add(1, std::memory_order_relaxed);
  }

  void ServerState::on_complete(int server, double latency_us, bool ok,
                                clock_utils::TimePoint now) {
    if (!in_range(server, n_)) return;
    Slot& s = slots_[static_cast<size_t>(server)];
    s.rif.fetch_sub(1, std::memory_order_relaxed);

    std::lock_guard<std::mutex> lk(s.mu);
    if (ok) {
      s.successes.fetch_add(1, std::memory_order_relaxed);
      s.consecutive_errors = 0;
      if (!s.has_latency) {
        s.ewma_us = latency_us;     // seed with the first sample instead of decaying from 0
        s.has_latency = true;
      } else {
        s.ewma_us = params_.ewma_alpha * latency_us + (1.0 - params_.ewma_alpha) * s.ewma_us;
      }
      return;
    }

    s.errors.fetch_add(1, std::memory_order_relaxed);
    ++s.consecutive_errors;
    // Only start a cooldown on the transition; late failures of queries that
    // were already in flight shouldn't keep pushing re-enable further out.
    if (params_.unhealthy_after > 0 && s.consecutive_errors >= params_.unhealthy_after &&
        s.healthy.load(std::memory_order_relaxed)) {
      s.healthy.store(false, std::memory_order_relaxed);
      s.unhealthy_since = now;
    }
  }

  int64_t ServerState::rif(int server) const {
    if (!in_range(server, n_)) return 0;
    Slot& s = slots_[static_cast<size_t>(server)];
    return s.rif.load(std::memory_order_relaxed);
  }

  int64_t ServerState::total_rif() const {
    int64_t sum = 0;
    for (size_t i = 0; i < n_; ++i) sum += slots_[i].rif.load(std::memory_order_relaxed);
    return sum;
  }

  double ServerState::ewma_latency_us(int server) const {
    if (!in_range(server, n_)) return 0.0;
    Slot& s = slots_[static_cast<size_t>(server)];
    std::lock_guard<std::mutex> lk(s.mu);
    return s.has_latency ? s.ewma_us : 0.0;
  }

  bool ServerState::has_latency(int server) const {
    if (!in_range(server, n_)) return false;
    Slot& s = slots_[static_cast<size_t>(server)];
    std::lock_guard<std::mutex> lk(s.mu);
    return s.has_latency;
  }

  uint64_t ServerState::successes(int server) const {
    if (!in_range(server, n_)) return 0;
    Slot& s = slots_[static_cast<size_t>(server)];
    return s.successes.load(std::memory_order_relaxed);
  }

  uint64_t ServerState::errors(int server) const {
    if (!in_range(server, n_)) return 0;
    Slot& s = slots_[static_cast<size_t>(server)];
    return s.errors.load(std::memory_order_relaxed);
  }

  int ServerState::consecutive_errors(int server) const {
    if (!in_range(server, n_)) return 0;
    Slot& s = slots_[static_cast<size_t>(server)];
    std::lock_guard<std::mutex> lk(s.mu);
    return s.consecutive_errors;
  }

  bool ServerState::is_healthy(int server, clock_utils::TimePoint now) const {
    if (!in_range(server, n_)) return false;
    Slot& s = slots_[static_cast<size_t>(server)];
    if (s.healthy.load(std::memory_order_relaxed)) return true;

    std::lock_guard<std::mutex> lk(s.mu);
    if (s.healthy.load(std::memory_order_relaxed)) return true;   // re-enabled meanwhile
    if (now - s.unhealthy_since >= params_.cooldown) {
      s.consecutive_errors = 0;
      s.healthy.store(true, std::memory_order_relaxed);
      return true;
    }
    return false;
  }

  void ServerState::mark_unhealthy(int server, clock_utils::TimePoint now) {
    if (!in_range(server, n_)) return;
    Slot& s = slots_[static_cast<size_t>(server)];
    std::lock_guard<std::mutex> lk(s.mu);
    s.healthy.store(false, std::memory_order_relaxed);
    s.unhealthy_since = now;
  }

  void ServerState::mark_healthy(int server) {
    if (!in_range(server, n_)) return;
    Slot& s = slots_[static_cast<size_t>(server)];
    std::lock_guard<std::mutex> lk(s.mu);
    s.consecutive_errors = 0;
    s.healthy.store(true, std::memory_order_relaxed);
  }

}
