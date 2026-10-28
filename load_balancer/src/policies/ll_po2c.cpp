#include "policies.h"

#include <algorithm>

#include "candidate_selection.h"

namespace lb {

  LlPo2cPolicy::LlPo2cPolicy(const PolicyDeps& deps)
      : servers_(deps.servers), state_(deps.state), rng_(derive_seed(deps.seed, seed_stream::kPolicy)) {}

  int LlPo2cPolicy::select() {
    return select_observed(nullptr);
  }

  int LlPo2cPolicy::select_observed(SelectionInfo* info) {
    if (info) *info = {};
    std::vector<int> healthy = healthy_indices(*state_, clock_utils::now());
    if (healthy.empty()) return -1;
    if (healthy.size() == 1) {
      if (info) {
        info->local_rif = state_->rif(healthy[0]);
        info->minimum_ties = 1;
        info->candidates = healthy;
        info->counts = {info->local_rif};
      }
      return healthy[0];
    }

    std::vector<size_t> pick;
    bool coin;
    {
      std::lock_guard<std::mutex> lk(mu_);
      pick = sample_without_replacement(healthy.size(), 2, rng_);
      coin = (rng_() & 1) != 0;
    }
    int a = healthy[pick[0]];
    int b = healthy[pick[1]];
    int64_t ra = state_->rif(a);
    int64_t rb = state_->rif(b);
    if (info) {
      info->local_rif = std::min(ra, rb);
      info->minimum_ties = ra == rb ? 2 : 1;
      info->candidates = {a, b};
      info->counts = {ra, rb};
    }
    if (ra < rb) return a;
    if (rb < ra) return b;
    return coin ? a : b;
  }

}
