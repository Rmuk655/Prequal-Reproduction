#include "policies.h"

#include <algorithm>
#include <limits>
#include <utility>

#include "candidate_selection.h"

namespace lb {

  LeastLoadedPolicy::LeastLoadedPolicy(const PolicyDeps& deps, std::string mode)
      : servers_(deps.servers), state_(deps.state), mode_(std::move(mode)),
        rng_(derive_seed(deps.seed, seed_stream::kPolicy)) {
    if (mode_ == "least_loaded_cyclic" && !servers_->empty()) {
      std::uniform_int_distribution<int> offset(0, static_cast<int>(servers_->size()) - 1);
      last_ = offset(rng_);
    }
  }

  int LeastLoadedPolicy::select() {
    return select_observed(nullptr);
  }

  int LeastLoadedPolicy::select_observed(SelectionInfo* info) {
    if (info) *info = {};
    std::vector<int> healthy = healthy_indices(*state_, clock_utils::now());
    if (healthy.empty()) return -1;

    // RIF reads are lock-free snapshots; concurrent sends may race, which is
    // inherent to client-local least-loaded and harmless.
    int64_t best = std::numeric_limits<int64_t>::max();
    std::vector<int> ties;
    for (int i : healthy) {
      int64_t r = state_->rif(i);
      if (info) {
        info->candidates.push_back(i);
        info->counts.push_back(r);
      }
      if (r < best) {
        best = r;
        ties.clear();
        ties.push_back(i);
      } else if (r == best) {
        ties.push_back(i);
      }
    }
    std::lock_guard<std::mutex> lk(mu_);
    if (info) {
      info->local_rif = best;
      info->minimum_ties = static_cast<int>(ties.size());
      info->previous_server = last_;
    }
    int chosen = ties[0];
    if (mode_ == "least_loaded_random") {
      chosen = pick_uniform(ties, rng_);
      last_ = chosen;
      return chosen;
    }
    int nearest = static_cast<int>(servers_->size()) + 1;
    for (int i : ties) {
      if (i == last_ && ties.size() > 1) continue;
      int distance = 0;
      if (last_ >= 0) {
        int n = static_cast<int>(servers_->size());
        int forward = (i - last_ + n) % n;
        int backward = (last_ - i + n) % n;
        distance = mode_ == "least_loaded_cyclic" ? forward : std::min(forward, backward);
      }
      if (distance < nearest) {
        nearest = distance;
        chosen = i;
      }
    }
    last_ = chosen;
    return chosen;
  }

}
