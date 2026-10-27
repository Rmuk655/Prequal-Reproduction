# Shared test helpers (fake backend, dead endpoint). Include root is tests/, so
# test files use #include "support/fake_backend.h".
add_library(test_support STATIC
  support/fake_backend.cpp
  support/dead_endpoint.cpp
)
target_include_directories(test_support PUBLIC ${CMAKE_CURRENT_SOURCE_DIR})
target_link_libraries(test_support PUBLIC common Threads::Threads)

file(GLOB UNIT_TESTS CONFIGURE_DEPENDS
  ${CMAKE_CURRENT_SOURCE_DIR}/unit/*.cpp
)

# One executable + CTest entry per test file (e.g. unit/test_probe_pool.cpp -> test_probe_pool).
foreach(test_src ${UNIT_TESTS})
  # Only files built on test_harness.h (which provides main()) belong here.
  # Anything else is a placeholder owned by someone else (e.g. the backend's
  # test_latency_estimator.cpp) and would fail to link. Such a file is a
  # configure dependency, so the build reconfigures as soon as it is edited and
  # picks the test up once it includes test_harness.h. (A test that needs the
  # backend's own libraries is better registered from backend/CMakeLists.txt.)
  file(READ ${test_src} test_text)
  string(FIND "${test_text}" "test_harness.h" harness_pos)
  if(harness_pos EQUAL -1)
    set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS ${test_src})
    get_filename_component(skipped_name ${test_src} NAME)
    message(STATUS "tests: skipping ${skipped_name} (does not include test_harness.h)")
    continue()
  endif()

  get_filename_component(test_name ${test_src} NAME_WE)
  add_executable(${test_name} ${test_src})
  target_include_directories(${test_name} PRIVATE ${CMAKE_CURRENT_SOURCE_DIR}/unit)
  target_link_libraries(${test_name} PRIVATE lb_core wg_core common test_support Threads::Threads)
  add_test(NAME ${test_name} COMMAND ${test_name})
  set_tests_properties(${test_name} PROPERTIES TIMEOUT 60)
endforeach()

# workload_generator CLI contract: --help succeeds, bad or missing arguments
# exit non-zero (WILL_FAIL inverts the result). The COMMAND names the target,
# so ctest runs the binary from this build tree.
add_test(NAME wg_cli_help COMMAND workload_generator --help)
set_tests_properties(wg_cli_help PROPERTIES TIMEOUT 10 PASS_REGULAR_EXPRESSION "usage: workload_generator")

add_test(NAME wg_cli_missing_servers COMMAND workload_generator --qps 10 --duration 1)
add_test(NAME wg_cli_bad_qps COMMAND workload_generator --servers 127.0.0.1:1 --qps abc)
add_test(NAME wg_cli_missing_load COMMAND workload_generator --servers 127.0.0.1:1)
add_test(NAME wg_cli_bad_policy COMMAND workload_generator --servers 127.0.0.1:1 --qps 1 --policy nope)
add_test(NAME wg_cli_inf_r_probe COMMAND workload_generator --servers 127.0.0.1:1 --qps 1 --r-probe inf)
add_test(NAME wg_cli_huge_timeout COMMAND workload_generator --servers 127.0.0.1:1 --qps 1 --timeout-ms 99999999999)
set_tests_properties(wg_cli_missing_servers wg_cli_bad_qps wg_cli_missing_load wg_cli_bad_policy
                     wg_cli_inf_r_probe wg_cli_huge_timeout
                     PROPERTIES WILL_FAIL TRUE TIMEOUT 10)

# The paper's fallback setting is a known key: no "unknown option" warning.
# (A zero-rate 50 ms run against a refused port exits 0 almost at once.)
add_test(NAME wg_cli_min_select_size_known
         COMMAND workload_generator --servers 127.0.0.1:1 --qps 0 --duration 50ms
                 --policy round_robin --min-select-size 2)
set_tests_properties(wg_cli_min_select_size_known PROPERTIES TIMEOUT 10
                     FAIL_REGULAR_EXPRESSION "unknown option")
