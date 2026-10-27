#include "work.h"
#include <algorithm>
#include <chrono>
#include <stdexcept>
#include <thread>
#include <time.h>

namespace backend {
uint64_t thread_cpu_ns() {
  timespec ts{};
  if (clock_gettime(CLOCK_THREAD_CPUTIME_ID, &ts) != 0)
    throw std::runtime_error("CLOCK_THREAD_CPUTIME_ID failed");
  return uint64_t(ts.tv_sec) * 1000000000 + ts.tv_nsec;
}

void account_cpu(std::atomic<uint64_t>& total, uint64_t& checkpoint) {
  const auto now = thread_cpu_ns();
  total.fetch_add(now - checkpoint, std::memory_order_relaxed);
  checkpoint = now;
}

void run_work(uint64_t cost_us, antagonist::Capacity& capacity,
              std::atomic<uint64_t>& cpu_ns, uint64_t& checkpoint, uint64_t& hash) {
  long double remaining_ns = static_cast<long double>(cost_us) * 1000;
  // Volatile state keeps the dependency chain observable, including under LTO.
  volatile uint64_t state = hash;
  while (remaining_ns > 0) {
    const double rate = capacity.per_worker();
    const uint64_t slice = static_cast<uint64_t>(std::min(remaining_ns, 100000.L));
    const uint64_t start = thread_cpu_ns();
    uint64_t end = start;
    do {
      state = (state ^ (state >> 27)) * 0x3c79ac492ba7b653ULL + 0x1c69b3f74ac4ae35ULL;
      end = thread_cpu_ns();
    } while (end - start < slice);
    const uint64_t used = end - start;
    remaining_ns -= used;
    const uint64_t previous = checkpoint;
    account_cpu(cpu_ns, checkpoint);
    // No idle credit: every CPU slice is followed by its own wall-time pause.
    // Re-read the independent capacity schedule before the next CPU slice.
    std::this_thread::sleep_for(std::chrono::duration<double, std::nano>(
        (checkpoint - previous) * (1.0 / rate - 1.0)));
  }
  hash = state;
}
}