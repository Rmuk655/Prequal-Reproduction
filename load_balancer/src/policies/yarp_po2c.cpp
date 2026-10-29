#include "policies.h"

#include "candidate_selection.h"

#include <algorithm>
#include <cmath>
#include <limits>
#include <stdexcept>

namespace lb {

  YarpPo2cPolicy::YarpPo2cPolicy(const PolicyDeps& deps, size_t candidates)
      : servers_(deps.servers), state_(deps.state), candidates_(candidates),
        rng_(derive_seed(deps.seed, seed_stream::kPolicy)), samples_(deps.servers->size()),
        poll_ms_(deps.yarp_poll_ms),
        probes_per_query_(std::min(deps.probe.r_probe, double(deps.servers->size()))),
        idle_seconds_(std::chrono::duration<double>(deps.probe.idle_probe_interval).count()) {
    if (candidates_ == 0) throw std::invalid_argument("YARP candidate count must be positive");
    poller_ = std::make_unique<PolicyPoller>(*servers_, deps.transport, false,
        [this](int server, const wire::Frame* frame, clock_utils::TimePoint began) {
          // A failed refresh leaves the previous sample usable until its TTL.
          if (!frame) return;
          wire::ProbeResp response;
          if (wire::decode_payload(frame->payload, response))
            on_probe(server, response.rif, clock_utils::now(), began);
        });
    if (poll_ms_ != 0) poller_->set_interval(poll_ms_);
    else on_rate(0);
  }

  YarpPo2cPolicy::~YarpPo2cPolicy() { stop(); }
  void YarpPo2cPolicy::start() { poller_->start(); }
  void YarpPo2cPolicy::stop() { poller_->stop(); }
  ProbeStats YarpPo2cPolicy::probe_stats() const { return poller_->stats(); }

  void YarpPo2cPolicy::on_rate(double qps) {
    if (!std::isfinite(qps) || qps < 0)
      throw std::runtime_error("YARP client QPS must be finite and nonnegative");
    if (poll_ms_ != 0) return;
    double probes = probes_per_query_ * qps;
    if (idle_seconds_ > 0) {
      // For Poisson arrivals, a gap permits one idle probe per full idle
      // interval. The expected extra rate is qps/(exp(qps*idle)-1).
      double x = qps * idle_seconds_;
      probes += qps > 0 ? qps * std::exp(-x) / -std::expm1(-x) : 1 / idle_seconds_;
    }
    // One polling round asks every server. Client QPS already includes the
    // division by client count, so N/probes seconds gives equal total traffic.
    poller_->set_interval(probes > 0 ? 1000 * servers_->size() / probes : 0);
  }

  void YarpPo2cPolicy::on_probe(int server, uint32_t rif, clock_utils::TimePoint now,
                              clock_utils::TimePoint request_started) {
    std::lock_guard<std::mutex> lk(mu_);
    if (server >= 0 && server < static_cast<int>(samples_.size()))
      samples_[server] = {rif, now, request_started == clock_utils::TimePoint{} ?
                                  now : request_started, true};
  }

  int YarpPo2cPolicy::select() {
    return select_observed(nullptr);
  }

  int YarpPo2cPolicy::select_observed(SelectionInfo* info) {
    if (info) *info = {};
    auto healthy = healthy_indices(*state_, clock_utils::now());
    if (healthy.empty()) return -1;
    std::lock_guard<std::mutex> lk(mu_);
    const auto now = clock_utils::now();
    auto age = [&](int server) -> int64_t {
      return samples_[server].valid ? std::chrono::duration_cast<std::chrono::microseconds>(
          now - samples_[server].received).count() : -1;
    };
    auto finish = [&](int chosen) {
      if (info) {
        info->local_rif = state_->rif(chosen);
        info->selected_cache_rif = samples_[chosen].valid ?
            static_cast<int64_t>(samples_[chosen].rif) : -1;
        info->selected_cache_age_us = age(chosen);
        info->selected_cache_age_upper_us = samples_[chosen].valid ?
            std::chrono::duration_cast<std::chrono::microseconds>(
                now - samples_[chosen].request_started).count() : -1;
      }
      return chosen;
    };
    if (healthy.size() == 1) {
      if (info) {
        info->candidates = healthy;
        info->counts = {state_->rif(healthy[0])};
        info->minimum_ties = 1;
        info->cache_rifs = {samples_[healthy[0]].valid ?
            static_cast<int64_t>(samples_[healthy[0]].rif) : -1};
        info->cache_age_us = {age(healthy[0])};
        info->cache_age_upper_us = {samples_[healthy[0]].valid ?
            std::chrono::duration_cast<std::chrono::microseconds>(
                now - samples_[healthy[0]].request_started).count() : -1};
      }
      return finish(healthy[0]);
    }
    const auto pick = sample_without_replacement(healthy.size(), candidates_, rng_);
    std::vector<int> ties;
    uint32_t minimum = std::numeric_limits<uint32_t>::max();
    bool unavailable = false;
    for (size_t index : pick) {
      const int server = healthy[index];
      const auto& sample = samples_[server];
      const auto sample_age = age(server);
      unavailable |= !sample.valid || sample_age > 2'000'000;
      if (info) {
        info->candidates.push_back(server);
        info->counts.push_back(state_->rif(server));
        info->cache_rifs.push_back(sample.valid ? static_cast<int64_t>(sample.rif) : -1);
        info->cache_age_us.push_back(sample_age);
        info->cache_age_upper_us.push_back(sample.valid ?
            std::chrono::duration_cast<std::chrono::microseconds>(
                now - sample.request_started).count() : -1);
      }
      if (sample.rif < minimum) {
        minimum = sample.rif;
        ties.clear();
      }
      if (sample.rif == minimum) ties.push_back(server);
    }
    if (unavailable) {
      if (info) info->cache_fallback = true;
      return finish(pick_uniform(healthy, rng_));
    }
    if (info) info->minimum_ties = static_cast<int>(ties.size());
    if (candidates_ == 2 && ties.size() == 2) {
      std::uniform_int_distribution<int> coin(0, 1);
      return finish(coin(rng_) ? ties[0] : ties[1]);
    }
    return finish(ties.size() == 1 ? ties[0] : pick_uniform(ties, rng_));
  }
}
