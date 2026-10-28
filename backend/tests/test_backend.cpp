#include "test_harness.h"
#include "capacity.h"
#include "rif_tracker.h"
#include "wire.h"
#include "work.h"

#include <cmath>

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
