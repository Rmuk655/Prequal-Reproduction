cmake_minimum_required(VERSION 3.28)
project(mini_prequal LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
set(CMAKE_EXPORT_COMPILE_COMMANDS ON)

# Optimised but debuggable by default; latency experiments are meaningless at -O0.
if(NOT CMAKE_BUILD_TYPE AND NOT CMAKE_CONFIGURATION_TYPES)
  set(CMAKE_BUILD_TYPE RelWithDebInfo CACHE STRING "Build type" FORCE)
endif()

add_compile_options(-Wall -Wextra)

find_package(Threads REQUIRED)

enable_testing()

add_subdirectory(common)
add_subdirectory(load_balancer)
add_subdirectory(workload-generator)
add_subdirectory(antagonist)
add_subdirectory(backend)
add_subdirectory(metrics)
add_subdirectory(tests)
