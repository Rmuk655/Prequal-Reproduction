add_library(backend_core STATIC src/rif_tracker.cpp src/work.cpp)
target_include_directories(backend_core PUBLIC include)
target_link_libraries(backend_core PUBLIC common antagonist_capacity Threads::Threads)

add_executable(backend_server src/main.cpp)
target_link_libraries(backend_server PRIVATE backend_core)

add_executable(test_backend tests/test_backend.cpp)
target_include_directories(test_backend PRIVATE ${PROJECT_SOURCE_DIR}/tests/unit)
target_link_libraries(test_backend PRIVATE backend_core)
add_test(NAME test_backend COMMAND test_backend)

# Not a test: run by hand, e.g. build/backend/bench_rif_tracker 4 2 single
add_executable(bench_rif_tracker bench/bench_rif_tracker.cpp)
target_link_libraries(bench_rif_tracker PRIVATE backend_core)
find_package(Python3 REQUIRED COMPONENTS Interpreter)
add_test(NAME backend_integration
  COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/tests/integration.py
          $<TARGET_FILE:backend_server> ${CMAKE_CURRENT_BINARY_DIR})
set_tests_properties(backend_integration PROPERTIES TIMEOUT 45)