#include "policies.h"

#include "candidate_selection.h"

namespace lb {

  RandomPolicy::RandomPolicy(const PolicyDeps& deps)
      : servers_(deps.servers), state_(deps.state), rng_(derive_seed(deps.seed, seed_stream::kPolicy)) {}

  int RandomPolicy::select() {
    // Health is read outside the lock; only the RNG needs serialising.
    std::vector<int> healthy = healthy_indices(*state_, clock_utils::now());
    std::lock_guard<std::mutex> lk(mu_);
    return pick_uniform(healthy, rng_);
  }

}
