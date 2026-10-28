#pragma once
#include <atomic>
#include <cstdint>
#include <chrono>
#include <mutex>
#include "capacity.h"

namespace backend {
class CpuPacer {
 public:
  void pace(uint64_t cpu_ns, std::chrono::steady_clock::time_point began, double capacity);

 private:
  std::mutex mutex_;
  std::chrono::steady_clock::time_point next_{};
};

// CPU time used by the calling thread, not elapsed time while it sleeps or waits.
uint64_t thread_cpu_ns();
// Spend cost_us on real computation, pausing between small slices to limit the rate.
void run_work(uint64_t cost_us, antagonist::Capacity& capacity,
              std::atomic<uint64_t>& cpu_ns, uint64_t& checkpoint, uint64_t& hash,
              CpuPacer* pacer = nullptr);
// Each worker owns its checkpoint; total combines measured CPU time from all workers.
void account_cpu(std::atomic<uint64_t>& total, uint64_t& checkpoint);
}