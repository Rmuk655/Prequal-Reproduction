# Library part, so tests can drive the generator without the CLI.
add_library(wg_core STATIC
  src/generator.cpp
  src/cost_distribution.cpp
  src/ramp_schedule.cpp
)
target_include_directories(wg_core PUBLIC include)
target_link_libraries(wg_core PUBLIC lb_core common Threads::Threads)

add_executable(workload_generator src/main.cpp)
target_link_libraries(workload_generator PRIVATE wg_core)
