#pragma once
#include <atomic>
#include <cstdint>
#include "capacity.h"

namespace backend {
uint64_t thread_cpu_ns();
void run_work(uint64_t cost_us, antagonist::Capacity& capacity,
              std::atomic<uint64_t>& cpu_ns, uint64_t& checkpoint, uint64_t& hash);
void account_cpu(std::atomic<uint64_t>& total, uint64_t& checkpoint);
}