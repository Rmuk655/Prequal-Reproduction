add_library(lb_core STATIC
  src/server_state.cpp
  src/candidate_selection.cpp
  src/probe_pool.cpp
  src/probe_manager.cpp
  src/policy_poller.cpp
  src/router.cpp
  src/policies/factory.cpp
  src/policies/random.cpp
  src/policies/round_robin.cpp
  src/policies/wrr.cpp
  src/policies/least_loaded.cpp
  src/policies/ll_po2c.cpp
  src/policies/prequal.cpp
  src/policies/yarp_po2c.cpp
)

target_include_directories(lb_core PUBLIC include)
# PUBLIC: lb headers include transport.h / clock.h / config.h from common.
target_link_libraries(lb_core PUBLIC common Threads::Threads)
