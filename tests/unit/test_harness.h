#pragma once
#include <chrono>
#include <cmath>
#include <cstdio>
#include <cstring>
#include <exception>
#include <functional>
#include <iostream>
#include <sstream>
#include <string>
#include <type_traits>
#include <utility>
#include <vector>

/*
 * Minimal header-only test framework (no gtest available offline).
 *
 * Each tests/unit/test_*.cpp is its own executable. This header provides
 * main() unless TEST_HARNESS_NO_MAIN is defined before including it, so a test
 * file is just TEST blocks.
 *
 *   CHECK(cond)              record failure, keep going
 *   CHECK_EQ(a, b)           ... printing both values when printable
 *   CHECK_NEAR(a, b, eps)    |a - b| <= eps
 *   CHECK_THROWS(expr)       expr must throw (any exception)
 *   REQUIRE(cond)            record failure and abort the current test
 *
 * An exception escaping a test fails it. `./test_x substr` runs only tests
 * whose name contains `substr`. Exit code is 0 iff every test passed.
 *
 * Usage Example
 *
 * #include "test_harness.h"
 *
 * TEST(adds_numbers) {
 *   CHECK_EQ(1 + 1, 2);
 *   CHECK_NEAR(0.1 + 0.2, 0.3, 1e-9);
 * }
 */

namespace th {

  struct TestCase {
    const char* name;
    void (*fn)();
  };

  inline std::vector<TestCase>& registry() {
    static std::vector<TestCase> r;
    return r;
  }

  struct Registrar {
    Registrar(const char* name, void (*fn)()) { registry().push_back({name, fn}); }
  };

  // Failures recorded by the currently running test.
  inline int& current_failures() {
    static int n = 0;
    return n;
  }

  struct RequireFailure {};   // thrown by REQUIRE; deliberately not a std::exception

  inline void report(const char* file, int line, const std::string& msg) {
    ++current_failures();
    std::fprintf(stderr, "    %s:%d: FAILED: %s\n", file, line, msg.c_str());
  }

  template <typename T, typename = void>
  struct is_printable : std::false_type {};
  template <typename T>
  struct is_printable<T, std::void_t<decltype(std::declval<std::ostream&>() << std::declval<const T&>())>>
      : std::true_type {};

  template <typename T>
  std::string stringify(const T& v) {
    if constexpr (std::is_same_v<T, bool>) {
      return v ? "true" : "false";
    } else if constexpr (std::is_enum_v<T>) {
      return std::to_string(static_cast<long long>(v));
    } else if constexpr (std::is_arithmetic_v<T>) {
      std::ostringstream os;
      os << +v;   // unary + so uint8_t/char print as numbers
      return os.str();
    } else if constexpr (is_printable<T>::value) {
      std::ostringstream os;
      os << v;
      return os.str();
    } else {
      return "<unprintable>";
    }
  }

  // CHECK_EQ(vec.size(), 3) is the common case; don't warn about sign mismatch.
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wsign-compare"
  template <typename A, typename B>
  void check_eq(const A& a, const B& b, const char* sa, const char* sb, const char* file, int line) {
    if (!(a == b)) {
      report(file, line, std::string(sa) + " == " + sb + "  (" + stringify(a) + " vs " + stringify(b) + ")");
    }
  }
#pragma GCC diagnostic pop

  inline void check_near(double a, double b, double eps, const char* sa, const char* sb,
                         const char* file, int line) {
    if (!(std::fabs(a - b) <= eps)) {
      report(file, line, std::string(sa) + " ~= " + sb + "  (" + stringify(a) + " vs " + stringify(b) +
                         ", eps " + stringify(eps) + ")");
    }
  }

  inline int run_all(int argc, char** argv) {
    const char* filter = argc > 1 ? argv[1] : nullptr;
    int passed = 0, failed = 0;
    for (const TestCase& tc : registry()) {
      if (filter && !std::strstr(tc.name, filter)) continue;
      current_failures() = 0;
      std::fprintf(stderr, "[ RUN  ] %s\n", tc.name);
      auto t0 = std::chrono::steady_clock::now();
      try {
        tc.fn();
      } catch (const RequireFailure&) {
        // already reported
      } catch (const std::exception& e) {
        report(__FILE__, __LINE__, std::string("uncaught exception: ") + e.what());
      } catch (...) {
        report(__FILE__, __LINE__, "uncaught non-std exception");
      }
      auto ms = std::chrono::duration_cast<std::chrono::milliseconds>(
                    std::chrono::steady_clock::now() - t0).count();
      if (current_failures() == 0) {
        ++passed;
        std::fprintf(stderr, "[  OK  ] %s (%lld ms)\n", tc.name, static_cast<long long>(ms));
      } else {
        ++failed;
        std::fprintf(stderr, "[ FAIL ] %s (%lld ms)\n", tc.name, static_cast<long long>(ms));
      }
    }
    std::fprintf(stderr, "\n%d passed, %d failed\n", passed, failed);
    return failed == 0 ? 0 : 1;
  }

}

#define TH_CONCAT_(a, b) a##b
#define TH_CONCAT(a, b) TH_CONCAT_(a, b)

#define TEST(name)                                                        \
  static void TH_CONCAT(th_test_, name)();                                \
  static ::th::Registrar TH_CONCAT(th_reg_, name)(#name, &TH_CONCAT(th_test_, name)); \
  static void TH_CONCAT(th_test_, name)()

#define CHECK(cond)                                                       \
  do {                                                                    \
    if (!(cond)) ::th::report(__FILE__, __LINE__, #cond);                 \
  } while (0)

#define CHECK_EQ(a, b) ::th::check_eq((a), (b), #a, #b, __FILE__, __LINE__)

#define CHECK_NEAR(a, b, eps)                                             \
  ::th::check_near(static_cast<double>(a), static_cast<double>(b),        \
                   static_cast<double>(eps), #a, #b, __FILE__, __LINE__)

#define CHECK_THROWS(expr)                                                \
  do {                                                                    \
    bool th_threw_ = false;                                               \
    try { (void)(expr); } catch (...) { th_threw_ = true; }               \
    if (!th_threw_) ::th::report(__FILE__, __LINE__, "expected throw: " #expr); \
  } while (0)

#define REQUIRE(cond)                                                     \
  do {                                                                    \
    if (!(cond)) {                                                        \
      ::th::report(__FILE__, __LINE__, "REQUIRE " #cond);                 \
      throw ::th::RequireFailure{};                                       \
    }                                                                     \
  } while (0)

#ifndef TEST_HARNESS_NO_MAIN
int main(int argc, char** argv) { return ::th::run_all(argc, argv); }
#endif
