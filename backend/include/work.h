#pragma once
#include <atomic>
#include <cstdint>
#include "capacity.h"

namespace backend {
// CPU time used by the calling thread, not elapsed time while it sleeps or waits.
uint64_t thread_cpu_ns();
// Spend cost_us on real computation, pausing between small slices to limit the rate.
void run_work(uint64_t cost_us, antagonist::Capacity& capacity,
              std::atomic<uint64_t>& cpu_ns, uint64_t& checkpoint, uint64_t& hash);
// Each worker owns its checkpoint; total combines measured CPU time from all workers.
void account_cpu(std::atomic<uint64_t>& total, uint64_t& checkpoint);
}