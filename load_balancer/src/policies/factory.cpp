#include "policy.h"

#include <stdexcept>

#include "policies.h"

namespace lb {

  std::vector<std::string> policy_names() {
    std::vector<std::string> names = {
        "random", "round_robin", "wrr", "least_loaded", "ll_po2c", "prequal",
        "yarp_po2c", "linear", "c3", "least_loaded_cyclic", "least_loaded_random"};
    for (int count = 1; count <= 10; ++count)
      if (count != 2) names.push_back("ll_po" + std::to_string(count) + "c");
    for (int count : {1, 3, 5, 10}) names.push_back("yarp_po" + std::to_string(count) + "c");
    return names;
  }

  std::unique_ptr<Policy> make_policy(const std::string& name, const PolicyDeps& deps_in) {
    if (!deps_in.servers) throw std::invalid_argument("make_policy: deps.servers is null");
    if (!deps_in.state) throw std::invalid_argument("make_policy: deps.state is null");
    // Policies return indices valid for both; a mismatch would mean out-of-range picks.
    if (deps_in.state->size() != deps_in.servers->size()) {
      throw std::invalid_argument("make_policy: deps.state has " +
                                  std::to_string(deps_in.state->size()) + " servers but deps.servers has " +
                                  std::to_string(deps_in.servers->size()));
    }

    PolicyDeps deps = deps_in;
    if (deps.pool.num_servers == 0) deps.pool.num_servers = deps.servers->size();

    if (name == "random") return std::make_unique<RandomPolicy>(deps);
    if (name == "round_robin") return std::make_unique<RoundRobinPolicy>(deps);
    if (name == "wrr") return std::make_unique<WrrPolicy>(deps);
    if (name == "least_loaded") return std::make_unique<LeastLoadedPolicy>(deps);
    if (name == "least_loaded_cyclic" || name == "least_loaded_random")
      return std::make_unique<LeastLoadedPolicy>(deps, name);
    if (name == "ll_po2c") return std::make_unique<LlPo2cPolicy>(deps);
    for (size_t count : {size_t{1}, size_t{3}, size_t{5}, size_t{10}}) {
      if (name == "yarp_po" + std::to_string(count) + "c") {
        if (!deps.transport) throw std::invalid_argument("make_policy: " + name + " needs deps.transport");
        return std::make_unique<YarpPo2cPolicy>(deps, count);
      }
    }
    for (size_t count = 1; count <= 10; ++count) {
      if (count != 2 && name == "ll_po" + std::to_string(count) + "c")
        return std::make_unique<LlPo2cPolicy>(deps, count);
    }
    if (name == "prequal" || name == "linear" || name == "c3" || name == "yarp_po2c") {
      if (!deps.transport) throw std::invalid_argument("make_policy: " + name + " needs deps.transport");
      if (name == "yarp_po2c") return std::make_unique<YarpPo2cPolicy>(deps);
      return std::make_unique<PrequalPolicy>(deps, name);
    }

    std::string known;
    for (const std::string& n : policy_names()) known += (known.empty() ? "" : ", ") + n;
    throw std::invalid_argument("make_policy: unknown policy '" + name + "' (known: " + known + ")");
  }

}
