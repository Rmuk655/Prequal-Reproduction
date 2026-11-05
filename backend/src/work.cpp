#include "work.h"
#include <algorithm>
#include <chrono>
#include <stdexcept>
#include <thread>
#include <time.h>

namespace backend {
void CpuPacer::pace(uint64_t cpu_ns, std::chrono::steady_clock::time_point began,
                    double capacity) {
  std::chrono::steady_clock::time_point deadline;
  {
    std::lock_guard<std::mutex> lock(mutex_);
    // Reserve aggregate CPU time without banking unused capacity during idle periods.
    next_ = std::max(next_, began) + std::chrono::duration_cast<std::chrono::steady_clock::duration>(
        std::chrono::duration<double, std::nano>(cpu_ns / capacity));
    deadline = next_;
  }
  std::this_thread::sleep_until(deadline);
}

uint64_t thread_cpu_ns() {
  timespec ts{};
  if (clock_gettime(CLOCK_THREAD_CPUTIME_ID, &ts) != 0)
    throw std::runtime_error("CLOCK_THREAD_CPUTIME_ID failed");
  return uint64_t(ts.tv_sec) * 1000000000 + ts.tv_nsec;
}

void account_cpu(std::atomic<uint64_t>& total, uint64_t& checkpoint) {
  const auto now = thread_cpu_ns();
  // Add only time since this worker's last update, so later updates do not recount it.
  total.fetch_add(now - checkpoint, std::memory_order_relaxed);
  checkpoint = now;
}

void run_work(uint64_t cost_us, antagonist::Capacity& capacity,
              std::atomic<uint64_t>& cpu_ns, uint64_t& checkpoint, uint64_t& hash,
              CpuPacer* pacer) {
  long double remaining_ns = static_cast<long double>(cost_us) * 1000;
  // Keep hash updates observable so the compiler cannot remove the CPU work.
  volatile uint64_t state = hash;
  while (remaining_ns > 0) {
    const double rate = pacer ? capacity.available(antagonist::Capacity::Clock::now(), true)
                             : capacity.per_worker();
    // Measure up to 100 CPU microseconds, then check available capacity again.
    const uint64_t slice = static_cast<uint64_t>(std::min(remaining_ns, 100000.L));
    const auto began = std::chrono::steady_clock::now();
    const uint64_t start = thread_cpu_ns();
    uint64_t end = start;
    do {
      state = (state ^ (state >> 27)) * 0x3c79ac492ba7b653ULL + 0x1c69b3f74ac4ae35ULL;
      end = thread_cpu_ns();
    } while (end - start < slice);
    const uint64_t used = end - start;
    remaining_ns -= used;
    const uint64_t previous = checkpoint;
    // Publish CPU use during long requests too, not just when a request completes.
    account_cpu(cpu_ns, checkpoint);
    // No idle credit: every CPU slice is followed by its own wall-time pause.
    // At rate .25, for example, 100 us of CPU needs another 300 us of sleep.
    if (pacer) {
      pacer->pace(checkpoint - previous, began, rate);
    } else {
      std::this_thread::sleep_for(std::chrono::duration<double, std::nano>(
          (checkpoint - previous) * (1.0 / rate - 1.0)));
    }
  }
  hash = state;
}
}