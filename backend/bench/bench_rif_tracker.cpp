// Throughput of admit()+complete() while one thread calls probe() in a loop.
// Usage: bench_rif_tracker [workers=4] [seconds=2] [single]
// "single" records every completion at admission RIF 1, so probe() sees one full bucket.
#include "rif_tracker.h"

#include <atomic>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <thread>
#include <vector>

int main(int argc, char** argv) {
  const int workers = argc > 1 ? std::atoi(argv[1]) : 4;
  const double seconds = argc > 2 ? std::atof(argv[2]) : 2.0;
  const bool single = argc > 3 && std::strcmp(argv[3], "single") == 0;
  backend::RifTracker tracker(std::chrono::seconds(60));
  // Fill the sample buffer to its 4096 cap so every probe works on a full window.
  for (int i = 0; i < 4096; ++i) {
    tracker.admit();
    tracker.complete(1, 100 + i % 900);
  }
  std::atomic<bool> stop{false};
  std::atomic<uint64_t> ops{0}, probes{0};
  std::vector<std::thread> threads;
  for (int w = 0; w < workers; ++w)
    threads.emplace_back([&, w] {
      uint64_t local = 0;
      while (!stop.load(std::memory_order_relaxed)) {
        const uint32_t rif = tracker.admit();
        tracker.complete(single ? 1 : rif, 100 + (local * 7 + w) % 900);
        ++local;
      }
      ops.fetch_add(local);
    });
  threads.emplace_back([&] {
    uint64_t local = 0;
    while (!stop.load(std::memory_order_relaxed)) {
      tracker.probe();
      ++local;
    }
    probes.fetch_add(local);
  });
  std::this_thread::sleep_for(std::chrono::duration<double>(seconds));
  stop = true;
  for (auto& t : threads) t.join();
  std::printf("workers=%d mode=%s admit+complete/s=%.0f probes/s=%.0f\n", workers,
              single ? "single" : "mixed", ops.load() / seconds, probes.load() / seconds);
  return 0;
}
