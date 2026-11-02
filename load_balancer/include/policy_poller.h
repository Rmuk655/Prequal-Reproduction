#pragma once
#include <atomic>
#include <condition_variable>
#include <functional>
#include <memory>
#include <mutex>
#include <thread>
#include <vector>

#include "probe_manager.h"
#include "wire.h"

namespace lb {

  // Independent persistent RPCs, all servers every 500ms unless adjusted.
  // Zero interval pauses polling. Each server gets a
  // 50ms total I/O deadline; route() only reads the policy's cached results.
  class PolicyPoller {
   public:
    using Callback = std::function<void(int, const wire::Frame*, clock_utils::TimePoint)>;
    PolicyPoller(const std::vector<ServerInfo>& servers,
                 std::shared_ptr<transport::Transport> transport,
                 bool telemetry, Callback callback, int timeout_ms = 50);
    ~PolicyPoller();
    void start();
    void stop();
    ProbeStats stats() const;
    void set_interval(double milliseconds);
    static double matched_interval_ms(size_t servers, double qps, double probes_per_query,
                                      clock_utils::Duration idle_interval);

   private:
    void run();
    const std::vector<ServerInfo>& servers_;
    std::shared_ptr<transport::Transport> transport_;
    bool telemetry_;
    Callback callback_;
    int timeout_ms_;
    std::atomic<bool> stopping_{true};
    std::atomic<uint64_t> sent_{0}, received_{0}, failed_{0};
    std::thread thread_;
    std::mutex mu_;
    std::condition_variable cv_;
    clock_utils::Duration interval_ = std::chrono::milliseconds(500);
  };
}
