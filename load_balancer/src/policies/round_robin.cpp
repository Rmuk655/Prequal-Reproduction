#include "policies.h"

#include "candidate_selection.h"

namespace lb {

  RoundRobinPolicy::RoundRobinPolicy(const PolicyDeps& deps)
      : servers_(deps.servers), state_(deps.state) {}

  int RoundRobinPolicy::select() {
    // Cycle over the healthy set rather than scanning forward from counter % n:
    // a forward scan would hand an unhealthy server's turns to its successor,
    // giving that one double share. While the healthy set is stable this is
    // an exact rotation over it; when it changes the order shifts once.
    std::vector<int> healthy = healthy_indices(*state_, clock_utils::now());
    if (healthy.empty()) return -1;
    uint64_t c = next_.fetch_add(1, std::memory_order_relaxed);
    return healthy[c % healthy.size()];
  }

}
