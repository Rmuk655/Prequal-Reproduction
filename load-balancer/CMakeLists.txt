file(GLOB LB_SOURCES CONFIGURE_DEPENDS
  ${CMAKE_CURRENT_SOURCE_DIR}/src/*.cpp
  ${CMAKE_CURRENT_SOURCE_DIR}/src/policies/*.cpp)

# main.cpp goes in the executable, everything else in the library (testable).
list(FILTER LB_SOURCES EXCLUDE REGEX ".*/src/main\\.cpp$")

add_library(lb_core STATIC ${LB_SOURCES})
target_include_directories(lb_core PUBLIC ${CMAKE_CURRENT_SOURCE_DIR}/include)
target_link_libraries(lb_core PUBLIC prequal::common)
target_compile_options(lb_core PRIVATE -Wall -Wextra)

# Only build the executable once src/main.cpp exists.
if(EXISTS ${CMAKE_CURRENT_SOURCE_DIR}/src/main.cpp)
  add_executable(load_balancer src/main.cpp)
  target_link_libraries(load_balancer PRIVATE lb_core)
endif()
