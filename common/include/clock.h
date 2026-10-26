#pragma once
#include <chrono>
#include <ctime>
#include <utility>

namespace clock_utils {
  // Monotonic on purpose: every deadline, timeout, probe age and latency in the
  // project is measured with this clock. high_resolution_clock is an alias of
  // system_clock in libstdc++, which jumps on NTP steps / manual changes and
  // would mass-expire (or never expire) requests and probes. steady_clock has
  // the same ns resolution on Linux.
  using Clock = std::chrono::steady_clock;
  using TimePoint = Clock::time_point;
  using Duration = Clock::duration;

  using Nanoseconds = std::chrono::nanoseconds;
  using Microseconds = std::chrono::microseconds;
  using Milliseconds = std::chrono::milliseconds;

  inline TimePoint now() {
      return Clock::now();
  }

  template<typename T>
  inline T duration_cast(Duration d) {
    return std::chrono::duration_cast<T>(d);
  }
}

/*
 * time_it : Can be used to time any function at ns accuracy. Uses clock_utils::Clock (steady_clock)
 * Usage Example
 *
 * #include <iostream>
 * #include "clock.h"
 *
 * // Function to measure `my_func(arg1, arg2... argn)`
 * int main() {
 *    clock_utils::Duration dur;
 *    auto result = time_it(dur, my_func, arg1, arg2, arg3... argn);
 *    
 *    cout << "Time taken (ns): " << dur.count();  
 * }
 */
template<typename Func, typename... Args>
decltype(auto) time_it(clock_utils::Duration& dur, Func&& func, Args&&... args) {
  auto start = clock_utils::now();
  decltype(auto) result = std::forward<Func>(func)(std::forward<Args>(args)...);
  auto end = clock_utils::now();

  dur = clock_utils::duration_cast<clock_utils::Nanoseconds>(end - start);
  return result;
}