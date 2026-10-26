#pragma once
#include <string>
#include <vector>

#include "clock.h"

/*
 * Offered-load schedule for the open-loop generator: a sequence of stages, each
 * with a duration and a rate that moves linearly from start_qps to end_qps
 * (a constant step when they are equal). Used to reproduce the paper's load
 * ramps (Fig. 6).
 *
 * Spec string: comma-separated stages "DURATION:QPS" or "DURATION:START-END".
 * DURATION is a number with unit "s" or "ms" (a bare number means seconds,
 * fractions allowed). QPS values are non-negative numbers.
 *   "10s:100,20s:100-400,500ms:50"
 *   -> 10 s at 100 qps, then 100 -> 400 qps over 20 s, then 0.5 s at 50 qps.
 * parse() throws std::invalid_argument with the offending stage on bad input
 * (empty spec, missing ':', bad unit, negative or non-positive duration,
 * negative rate).
 *
 * Usage Example
 *
 * #include "ramp_schedule.h"
 *
 * auto sched = wg::RampSchedule::parse("5s:100,10s:100-1000");
 * double r = sched.rate_at(7.5);          // 100 + 0.25 * 900 = 325 qps
 * auto end = sched.total_duration();      // 15 s
 */

namespace wg {

  struct RampStage {
    clock_utils::Duration duration{};
    double start_qps = 0.0;
    double end_qps = 0.0;
  };

  class RampSchedule {
   public:
    RampSchedule() = default;
    explicit RampSchedule(std::vector<RampStage> stages);

    static RampSchedule parse(const std::string& spec);
    static RampSchedule constant(double qps, clock_utils::Duration duration);

    void add_stage(const RampStage& stage);

    // Rate at time t since the start. 0 for t < 0 or t >= total_duration().
    // At a stage boundary the later stage's start rate applies.
    double rate_at(clock_utils::Duration t) const;
    double rate_at(double t_seconds) const;

    clock_utils::Duration total_duration() const;
    double total_seconds() const;
    // Max rate over the whole schedule (the thinning bound); 0 if empty.
    double max_rate() const;
    // Expected number of arrivals (integral of the rate) - useful for tests.
    double expected_requests() const;

    const std::vector<RampStage>& stages() const { return stages_; }
    bool empty() const { return stages_.empty(); }

   private:
    std::vector<RampStage> stages_;
  };

}
