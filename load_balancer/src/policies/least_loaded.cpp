#include "policies.h"

#include <limits>

#include "candidate_selection.h"

namespace lb {

  LeastLoadedPolicy::LeastLoadedPolicy(const PolicyDeps& deps)
      : servers_(deps.servers), state_(deps.state), rng_(derive_seed(deps.seed, seed_stream::kPolicy)) {}

  int LeastLoadedPolicy::select() {
    std::vector<int> healthy = healthy_indices(*state_, clock_utils::now());
    if (healthy.empty()) return -1;

    // RIF reads are lock-free snapshots; concurrent sends may race, which is
    // inherent to client-local least-loaded and harmless.
    int64_t best = std::numeric_limits<int64_t>::max();
    std::vector<int> ties;
    for (int i : healthy) {
      int64_t r = state_->rif(i);
      if (r < best) {
        best = r;
        ties.clear();
        ties.push_back(i);
      } else if (r == best) {
        ties.push_back(i);
      }
    }
    // Random tie-break so an idle cluster doesn't funnel everything to server 0.
    if (ties.size() == 1) return ties[0];
    std::lock_guard<std::mutex> lk(mu_);
    return pick_uniform(ties, rng_);
  }

}
