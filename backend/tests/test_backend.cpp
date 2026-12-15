#include "test_harness.h"
#include "capacity.h"
#include "rif_tracker.h"
#include "wire.h"
#include "work.h"

#include <algorithm>
#include <atomic>
#include <cmath>
#include <cstdio>
#include <fstream>
#include <limits>
#include <random>
#include <thread>
#include <utility>
#include <vector>
#include <unistd.h>

namespace {
struct EpochFile {
  std::string path;
  EpochFile() {
    char name[] = "/tmp/prequal_epoch_XXXXXX";
    const int fd = ::mkstemp(name);
    if (fd < 0) throw std::runtime_error("could not create epoch test file");
    ::close(fd);
    path = name;
    std::remove(path.c_str());
  }
  ~EpochFile() { std::remove(path.c_str()); }
};
}

TEST(query_extended_wire_contract) {
  const auto f = wire::make_query_resp(42, wire::Status::OK, 987654, 7, 123456);
  wire::QueryResp r;
  REQUIRE(wire::decode_payload(f.payload, r));
  CHECK_EQ(f.payload.size(), 21u);
  CHECK_EQ(r.server_latency_us, 987654u);
  CHECK_EQ(r.rif_at_admission, 7u);
  CHECK_EQ(r.service_time_us, 123456u);
  CHECK_EQ(wire::get_u32(f.payload.data() + 9), 7u);
  CHECK_EQ(wire::get_u64(f.payload.data() + 13), 123456u);
  REQUIRE(wire::decode_payload(wire::make_query_resp(1, wire::Status::OK, 2).payload, r));
  CHECK_EQ(r.rif_at_admission, 0u);
  CHECK_EQ(r.service_time_us, 0u);
  auto bad = f.payload;
  bad.pop_back();
  CHECK(!wire::decode_payload(bad, r));
  bad = f.payload;
  bad.push_back(0);
  CHECK(!wire::decode_payload(bad, r));
}

TEST(telemetry_wire_roundtrip_and_strict_sizes) {
  const wire::TelemetryResp original{0x102030405060708ULL, 98765, 123456, 8, 250000};
  const auto f = wire::make_telemetry_resp(7, original);
  const auto bytes = wire::encode_frame(f);
  wire::Frame parsed;
  size_t used = 0;
  REQUIRE(wire::try_parse_frame(bytes.data(), bytes.size(), parsed, used) == wire::ParseResult::OK);
  CHECK_EQ(used, 45u);
  CHECK(parsed.type == wire::MsgType::TELEMETRY_RESP);
  CHECK_EQ(parsed.request_id, 7u);
  wire::TelemetryResp result;
  REQUIRE(wire::decode_payload(parsed.payload, result));
  CHECK_EQ(result.completed, original.completed);
  CHECK_EQ(result.cpu_us, original.cpu_us);
  CHECK_EQ(result.elapsed_us, original.elapsed_us);
  CHECK_EQ(result.rif, original.rif);
  CHECK_EQ(result.allocation_ppm, original.allocation_ppm);
  auto bad = parsed.payload;
  bad.pop_back();
  CHECK(!wire::decode_payload(bad, result));
  bad = parsed.payload;
  bad.push_back(0);
  CHECK(!wire::decode_payload(bad, result));
  const auto request = wire::make_telemetry(9);
  CHECK(request.type == wire::MsgType::TELEMETRY);
  CHECK(request.payload.empty());
}

TEST(rif_tracks_queued_work_and_uses_nearest_bucket_median) {
  backend::RifTracker tracker;
  const auto now = backend::RifTracker::Clock::now();
  CHECK_EQ(tracker.admit(), 1u);
  CHECK_EQ(tracker.admit(), 2u);
  CHECK_EQ(tracker.admit(), 3u);
  CHECK_EQ(tracker.probe(now).rif, 3u);
  tracker.complete(1, 100, now);
  tracker.complete(2, 400, now);
  CHECK_EQ(tracker.probe(now).rif, 1u);
  CHECK_EQ(tracker.probe(now).latency_us, 100u);
  tracker.complete(3, 900, now);
  CHECK_EQ(tracker.probe(now).rif, 0u);
  CHECK_EQ(tracker.probe(now).latency_us, 100u);
  tracker.admit();
  tracker.complete(1, 300, now);
  CHECK_EQ(tracker.probe(now).latency_us, 200u);
  tracker.admit();
  tracker.admit();
  tracker.admit();
  tracker.admit();
  CHECK_EQ(tracker.probe(now).latency_us, 900u);
  CHECK_EQ(tracker.probe(now + std::chrono::milliseconds(101)).latency_us, 0u);
}

TEST(rif_samples_bounded_and_history_configurable) {
  backend::RifTracker tracker(std::chrono::milliseconds(500));
  const auto now = backend::RifTracker::Clock::now();
  for (int i = 0; i < 4096; ++i) {
    tracker.admit();
    tracker.complete(1, 10, now);
  }
  for (int i = 0; i < 4096; ++i) {
    tracker.admit();
    tracker.complete(1, 100, now);
  }
  CHECK_EQ(tracker.probe(now + std::chrono::milliseconds(200)).latency_us, 100u);
  CHECK_EQ(tracker.probe(now + std::chrono::milliseconds(501)).latency_us, 0u);
}

TEST(retained_latency_marks_empty_history_without_reporting_busy_server_as_fastest) {
  backend::RifTracker tracker(std::chrono::milliseconds(100), true);
  const auto now = backend::RifTracker::Clock::now();
  CHECK(tracker.probe(now).latency_stale);
  CHECK_EQ(tracker.probe(now).latency_us, 0u);
  tracker.admit();
  tracker.complete(1, 100, now);
  tracker.admit();
  tracker.complete(1, 300, now);
  const auto fresh = tracker.probe(now);
  CHECK_EQ(fresh.latency_us, 200u);
  CHECK(!fresh.latency_stale);
  tracker.admit();
  const auto stale = tracker.probe(now + std::chrono::milliseconds(101));
  CHECK_EQ(stale.rif, 1u);
  CHECK_EQ(stale.latency_us, 200u);
  CHECK(stale.latency_stale);
  tracker.complete(1, 500, now + std::chrono::milliseconds(102));
  const auto recovered = tracker.probe(now + std::chrono::milliseconds(102));
  CHECK_EQ(recovered.latency_us, 500u);
  CHECK(!recovered.latency_stale);
}

TEST(retained_latency_without_earlier_probe_uses_last_completion) {
  backend::RifTracker tracker(std::chrono::milliseconds(100), true);
  const auto now = backend::RifTracker::Clock::now();
  tracker.admit();
  tracker.complete(1, 300, now);
  const auto stale = tracker.probe(now + std::chrono::milliseconds(101));
  CHECK_EQ(stale.latency_us, 300u);
  CHECK(stale.latency_stale);
}

namespace {
// The earlier probe(): nearest admission-RIF bucket, full sort, mean of the two middle values.
uint64_t sorted_bucket_median(const std::vector<std::pair<uint32_t, uint64_t>>& samples,
                              uint32_t rif) {
  const uint32_t target = std::max(1u, rif);
  uint32_t distance = std::numeric_limits<uint32_t>::max();
  std::vector<uint64_t> latencies;
  for (const auto& [sample_rif, latency] : samples) {
    const uint32_t d = sample_rif > target ? sample_rif - target : target - sample_rif;
    if (d < distance) { distance = d; latencies.clear(); }
    if (d == distance) latencies.push_back(latency);
  }
  if (latencies.empty()) return 0;
  std::sort(latencies.begin(), latencies.end());
  const auto n = latencies.size();
  const uint64_t low = latencies[(n - 1) / 2], high = latencies[n / 2];
  return low + (high - low) / 2;
}
}

TEST(rif_probe_median_matches_full_sort_on_random_data) {
  std::mt19937_64 rng(42);
  for (const size_t size : {0u, 1u, 2u, 3u, 4u, 7u, 100u, 101u, 1000u, 4095u, 4096u}) {
    for (int round = 0; round < 5; ++round) {
      backend::RifTracker tracker(std::chrono::seconds(60));
      const auto now = backend::RifTracker::Clock::now();
      std::vector<std::pair<uint32_t, uint64_t>> samples;
      // Few distinct values in odd rounds so duplicates sit on the median.
      const uint64_t span = round % 2 ? 5 : std::numeric_limits<uint64_t>::max();
      for (size_t i = 0; i < size; ++i) {
        // Round 0 keeps one bucket; later rounds spread samples over RIF 1-5.
        const uint32_t rif = round == 0 ? 1 : 1 + rng() % 5;
        const uint64_t latency = rng() % span;
        tracker.admit();
        tracker.complete(rif, latency, now);
        samples.push_back({rif, latency});
      }
      const uint32_t queued = round % 4;
      for (uint32_t i = 0; i < queued; ++i) tracker.admit();
      const auto resp = tracker.probe(now);
      CHECK_EQ(resp.rif, queued);
      CHECK_EQ(resp.latency_us, sorted_bucket_median(samples, queued));
    }
  }
}

TEST(rif_concurrent_admit_complete_probe_keeps_counts_consistent) {
  backend::RifTracker tracker(std::chrono::seconds(60), true);
  constexpr int kWorkers = 4, kOps = 20000;
  std::atomic<bool> done{false};
  std::atomic<int> bad_probes{0}, probes{0};
  std::thread prober([&] {
    while (!done.load()) {
      const auto resp = tracker.probe();
      if (resp.rif > kWorkers || (resp.latency_us && (resp.latency_us < 10 || resp.latency_us > 1000)))
        bad_probes.fetch_add(1);
      probes.fetch_add(1);
    }
  });
  std::vector<std::thread> workers;
  std::atomic<int> bad_admits{0};
  for (int w = 0; w < kWorkers; ++w)
    workers.emplace_back([&, w] {
      for (int i = 0; i < kOps; ++i) {
        const uint32_t rif = tracker.admit();
        if (rif < 1 || rif > kWorkers) bad_admits.fetch_add(1);
        tracker.complete(rif, 10 + (i * 7 + w) % 991);
      }
    });
  for (auto& t : workers) t.join();
  done = true;
  prober.join();
  CHECK_EQ(bad_admits.load(), 0);
  CHECK_EQ(bad_probes.load(), 0);
  CHECK(probes.load() > 0);
  const auto final_resp = tracker.probe();
  CHECK_EQ(final_resp.rif, 0u);
  CHECK(final_resp.latency_us >= 10 && final_resp.latency_us <= 1000);
  CHECK_EQ(tracker.admit(), 1u);
}

TEST(stale_probe_wire_marker_roundtrips_and_rejects_malformed_extensions) {
  wire::ProbeResp result;
  auto frame = wire::make_probe_resp(1, 7, 300, true);
  CHECK_EQ(frame.payload.size(), 13u);
  REQUIRE(wire::decode_payload(frame.payload, result));
  CHECK_EQ(result.rif, 7u);
  CHECK_EQ(result.latency_us, 300u);
  CHECK(result.latency_stale);
  REQUIRE(wire::decode_payload(wire::make_probe_resp(1, 2, 100).payload, result));
  CHECK(!result.latency_stale);
  frame.payload.back() = 2;
  CHECK(!wire::decode_payload(frame.payload, result));
  frame.payload.back() = 0;
  CHECK(!wire::decode_payload(frame.payload, result));
  frame.payload.push_back(1);
  CHECK(!wire::decode_payload(frame.payload, result));
}

TEST(embedded_antagonist_independent_capacity_intervals) {
  antagonist::Capacity off(.25, .5, 2, false, 1000, 7);
  CHECK_EQ(off.available(), .5);
  CHECK_EQ(off.per_worker(), .25);
  antagonist::Capacity on(.25, .5, 2, true, 1000, 7);
  bool active = false, inactive = false;
  const auto now = antagonist::Capacity::Clock::now();
  for (int i = 0; i < 100; ++i) {
    const double rate = on.available(now + std::chrono::milliseconds(i * 100));
    CHECK(rate == .25 || rate == .5);
    active |= rate == .25;
    inactive |= rate == .5;
  }

  CHECK(active);
  CHECK(inactive);
}

TEST(shared_epoch_removes_launch_offset_and_preserves_time_scaled_antagonist_trace) {
  using Clock = antagonist::Capacity::Clock;
  const auto start = Clock::time_point(std::chrono::seconds(10));
  for (const std::string pattern : {"exponential", "periodic", "taper", "ramp", "poisson"}) {
    EpochFile epoch;
    antagonist::Capacity dedicated(.25, 1, 10, true, 1000, 43, 2000, 8000, 0,
                                    pattern, Clock::time_point(std::chrono::seconds(1)), epoch.path);
    antagonist::Capacity packed(.025, .1, 10, true, 10000, 43, 20000, 80000, 0,
                                 pattern, Clock::time_point(std::chrono::seconds(7)), epoch.path);
    antagonist::Capacity expected(.25, 1, 10, true, 1000, 43, 2000, 8000, 0, pattern, start);
    CHECK_EQ(dedicated.available(start - std::chrono::milliseconds(1)), 1.);
    CHECK_EQ(packed.available(start - std::chrono::milliseconds(1)), .1);
    CHECK_THROWS(dedicated.available(start, true));
    { std::ofstream stream(epoch.path); stream << "10000000\n"; }
    CHECK_EQ(dedicated.available(start - std::chrono::milliseconds(1)), 1.);
    CHECK_EQ(packed.available(start - std::chrono::milliseconds(1)), .1);
    CHECK_THROWS(dedicated.available(start - std::chrono::milliseconds(1), true));
    for (int i = 0; i < 600; ++i) {
      const auto reference_time = start + std::chrono::milliseconds(i * 50);
      const double reference = dedicated.available(reference_time);
      CHECK_EQ(reference, expected.available(reference_time));
      CHECK(std::abs(packed.available(start + std::chrono::milliseconds(i * 500))
                     - reference * .1) < 1e-12);
    }
  }
}

TEST(shared_epoch_rejects_malformed_and_out_of_range_publications) {
  using Clock = antagonist::Capacity::Clock;
  EpochFile epoch;
  antagonist::Capacity capacity(.25, 1, 10, true, 1000, 43, 2000, 8000, 0,
                                 "exponential", Clock::time_point{}, epoch.path);
  for (const std::string text : {"not-an-epoch", "0", "-1", "18446744073709551615",
                                  "10000000 extra"}) {
    { std::ofstream stream(epoch.path); stream << text; }
    CHECK_THROWS(capacity.available(Clock::time_point(std::chrono::seconds(10))));
  }
}

TEST(real_work_cpu_budget_and_capacity_pacing) {
  antagonist::Capacity capacity(.25, .25, 1, false, 1000, 7);
  std::atomic<uint64_t> cpu_ns{0};
  uint64_t checkpoint = backend::thread_cpu_ns(), hash = 42;
  const auto began = std::chrono::steady_clock::now();
  backend::run_work(5000, capacity, cpu_ns, checkpoint, hash);
  const auto wall_us = std::chrono::duration_cast<std::chrono::microseconds>(
      std::chrono::steady_clock::now() - began).count();
  CHECK(cpu_ns.load() >= 5000000);
  CHECK(wall_us >= 15000);
  CHECK(hash != 42);
}

TEST(aggregate_pacing_lends_idle_worker_capacity_without_exceeding_total_budget) {
  antagonist::Capacity capacity(.25, .25, 10, false, 1000, 7);
  backend::CpuPacer pacer;
  std::atomic<uint64_t> cpu_ns{0};
  uint64_t checkpoint = backend::thread_cpu_ns(), hash = 42;
  const auto began = std::chrono::steady_clock::now();
  backend::run_work(5000, capacity, cpu_ns, checkpoint, hash, &pacer);
  const auto elapsed = std::chrono::steady_clock::now() - began;
  CHECK(elapsed >= std::chrono::milliseconds(19));
  CHECK(elapsed < std::chrono::milliseconds(150));
  CHECK(cpu_ns.load() >= 5000000);

  std::vector<std::thread> workers;
  const auto concurrent_began = std::chrono::steady_clock::now();
  const auto cpu_before = cpu_ns.load();
  for (int i = 0; i < 10; ++i) workers.emplace_back([&, i] {
    uint64_t check = backend::thread_cpu_ns(), state = i + 1;
    backend::run_work(5000, capacity, cpu_ns, check, state, &pacer);
  });
  for (auto& worker : workers) worker.join();
  CHECK(cpu_ns.load() - cpu_before >= 50000000);
  CHECK(std::chrono::steady_clock::now() - concurrent_began >= std::chrono::milliseconds(190));
}

TEST(archived_antagonist_can_reduce_capacity_below_allocation) {
  antagonist::Capacity capacity(.25, 1, 10, true, 100, 7, 100, 100, 8);
  const auto start = antagonist::Capacity::Clock::now();
  bool constrained = false;
  for (int i = 0; i < 100; ++i) {
    const double rate = capacity.available(start + std::chrono::milliseconds(i * 100));
    CHECK(rate == .125 || rate == 1);
    constrained |= rate == .125;
  }
  CHECK(constrained);
}

TEST(shared_core_antagonist_scales_the_backend_share_not_a_whole_core) {
  const auto start = antagonist::Capacity::Clock::time_point(std::chrono::seconds(1));
  for (const double quota : {.1, .0769}) {
    for (const double multiplier : {0., 8.}) {
      for (const std::string shape : {"exponential", "periodic", "taper", "ramp", "poisson"}) {
        antagonist::Capacity reference(.25, 1, 1, true, 1000, 7,
                                       200, 800, multiplier, shape, start);
        antagonist::Capacity shared(.25 * quota, quota, 1, true, 1000, 7,
                                    200, 800, multiplier, shape, start);
        for (int i = 0; i < 1000; ++i) {
          const auto now = start + std::chrono::milliseconds(i * 10);
          CHECK(std::abs(shared.available(now) - quota * reference.available(now)) < 1e-12);
        }
      }
    }
  }
}

TEST(antagonist_shapes_are_seeded_and_independent_of_sampling_frequency) {
  const auto start = antagonist::Capacity::Clock::time_point(std::chrono::seconds(1));
  for (const std::string shape : {"exponential", "periodic", "taper", "ramp", "poisson"}) {
    antagonist::Capacity dense(.25, 1, 1, true, 1000, 7, 200, 800, 8, shape, start);
    antagonist::Capacity sparse(.25, 1, 1, true, 1000, 7, 200, 800, 8, shape, start);
    bool intermediate = false;
    for (int i = 0; i < 10000; ++i) {
      const auto now = start + std::chrono::milliseconds(i * 10);
      double capacity = dense.available(now);
      CHECK(capacity >= .125 && capacity <= 1);
      intermediate |= capacity > .125 && capacity < 1;
      if (i % 25 == 0) CHECK_EQ(capacity, sparse.available(now));
    }
    CHECK(intermediate == (shape == "taper" || shape == "ramp"));
  }
}

TEST(antagonist_shapes_match_average_loss_without_changing_peak_severity) {
  const auto start = antagonist::Capacity::Clock::time_point(std::chrono::seconds(1));
  for (const std::string shape : {"periodic", "taper", "ramp", "poisson"}) {
    const bool gradual = shape == "taper" || shape == "ramp";
    antagonist::Capacity capacity(.25, 1, 1, true, 1000, 7,
        gradual ? 400 : 200, shape == "poisson" ? 896 : (gradual ? 600 : 800),
        8, shape, start);
    double sum = 0;
    for (int i = 0; i < 100000; ++i)
      sum += capacity.available(start + std::chrono::milliseconds(i * 10));
    // All four parameter sets remove about 20% of the possible .875-core loss.
    CHECK(std::abs(sum / 100000 - .825) < .02);
  }
}
