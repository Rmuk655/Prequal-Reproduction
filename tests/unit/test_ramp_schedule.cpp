// RampSchedule: spec parsing, piecewise-linear rate, totals, errors.
#include <chrono>
#include <stdexcept>
#include <string>

#include "ramp_schedule.h"
#include "test_harness.h"

namespace {

  using namespace std::chrono_literals;

  bool throws_invalid(const std::string& spec) {
    try {
      wg::RampSchedule::parse(spec);
    } catch (const std::invalid_argument&) {
      return true;
    } catch (...) {
      return false;
    }
    return false;
  }

}

TEST(parse_header_example) {
  wg::RampSchedule s = wg::RampSchedule::parse("10s:100,20s:100-400,500ms:50");
  REQUIRE(s.stages().size() == 3u);
  CHECK(s.stages()[0].duration == clock_utils::Duration(10s));
  CHECK_NEAR(s.stages()[0].start_qps, 100, 0);
  CHECK_NEAR(s.stages()[0].end_qps, 100, 0);
  CHECK(s.stages()[1].duration == clock_utils::Duration(20s));
  CHECK_NEAR(s.stages()[1].start_qps, 100, 0);
  CHECK_NEAR(s.stages()[1].end_qps, 400, 0);
  CHECK(s.stages()[2].duration == clock_utils::Duration(500ms));
  CHECK_NEAR(s.stages()[2].start_qps, 50, 0);

  CHECK(s.total_duration() == clock_utils::Duration(30500ms));
  CHECK_NEAR(s.total_seconds(), 30.5, 1e-9);
  CHECK_NEAR(s.max_rate(), 400, 0);
  // 10*100 + 20*(100+400)/2 + 0.5*50
  CHECK_NEAR(s.expected_requests(), 6025, 1e-6);
  CHECK(!s.empty());
}

TEST(rate_is_piecewise_linear) {
  wg::RampSchedule s = wg::RampSchedule::parse("10s:100,20s:100-400,500ms:50");
  CHECK_NEAR(s.rate_at(-1.0), 0, 0);
  CHECK_NEAR(s.rate_at(0.0), 100, 1e-9);
  CHECK_NEAR(s.rate_at(5.0), 100, 1e-9);
  CHECK_NEAR(s.rate_at(10.0), 100, 1e-9);
  CHECK_NEAR(s.rate_at(20.0), 250, 1e-6);
  CHECK_NEAR(s.rate_at(25.0), 325, 1e-6);
  CHECK_NEAR(s.rate_at(30.25), 50, 1e-9);
  CHECK_NEAR(s.rate_at(30.5), 0, 0);
  CHECK_NEAR(s.rate_at(100.0), 0, 0);
  // Duration overload agrees.
  CHECK_NEAR(s.rate_at(clock_utils::Duration(20s)), 250, 1e-6);
  CHECK_NEAR(s.rate_at(clock_utils::Duration(-1s)), 0, 0);
}

TEST(boundary_takes_later_stage) {
  wg::RampSchedule s = wg::RampSchedule::parse("1s:100,1s:200");
  CHECK_NEAR(s.rate_at(0.999), 100, 1e-9);
  CHECK_NEAR(s.rate_at(1.0), 200, 1e-9);
  CHECK_NEAR(s.rate_at(clock_utils::Duration(1s)), 200, 1e-9);
}

TEST(downward_ramp) {
  wg::RampSchedule s = wg::RampSchedule::parse("4s:400-0");
  CHECK_NEAR(s.rate_at(1.0), 300, 1e-6);
  CHECK_NEAR(s.rate_at(3.0), 100, 1e-6);
  CHECK_NEAR(s.max_rate(), 400, 0);
  CHECK_NEAR(s.expected_requests(), 800, 1e-6);
}

TEST(units_and_fractions) {
  wg::RampSchedule s = wg::RampSchedule::parse("2:10");   // bare number = seconds
  CHECK(s.total_duration() == clock_utils::Duration(2s));
  s = wg::RampSchedule::parse("1.5s:10");
  CHECK(s.total_duration() == clock_utils::Duration(1500ms));
  s = wg::RampSchedule::parse("250ms:12.5");
  CHECK(s.total_duration() == clock_utils::Duration(250ms));
  CHECK_NEAR(s.rate_at(0.1), 12.5, 1e-9);
  s = wg::RampSchedule::parse("1s:0");
  CHECK_NEAR(s.max_rate(), 0, 0);
}

TEST(parse_errors) {
  CHECK(throws_invalid(""));
  CHECK(throws_invalid("10s"));
  CHECK(throws_invalid("10x:5"));
  CHECK(throws_invalid("0s:5"));
  CHECK(throws_invalid("-1s:5"));
  CHECK(throws_invalid("10s:-5"));
  CHECK(throws_invalid("10s:abc"));
  CHECK(throws_invalid("abc:5"));
  CHECK(throws_invalid("10s:5,bogus"));
}

TEST(constant_and_add_stage) {
  wg::RampSchedule s = wg::RampSchedule::constant(250, std::chrono::seconds(3));
  REQUIRE(s.stages().size() == 1u);
  CHECK_NEAR(s.rate_at(1.0), 250, 0);
  CHECK_NEAR(s.max_rate(), 250, 0);
  CHECK_NEAR(s.expected_requests(), 750, 1e-6);

  s.add_stage({std::chrono::seconds(2), 250, 650});
  CHECK(s.total_duration() == clock_utils::Duration(5s));
  CHECK_NEAR(s.rate_at(4.0), 450, 1e-6);
  CHECK_NEAR(s.max_rate(), 650, 0);
}

TEST(empty_schedule) {
  wg::RampSchedule s;
  CHECK(s.empty());
  CHECK_NEAR(s.max_rate(), 0, 0);
  CHECK(s.total_duration() == clock_utils::Duration::zero());
  CHECK_NEAR(s.rate_at(0.0), 0, 0);
  CHECK_NEAR(s.expected_requests(), 0, 0);
}
