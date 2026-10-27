#include "policies.h"

#include "candidate_selection.h"

#include <algorithm>
#include <cmath>
#include <stdexcept>

namespace lb {

  YarpPo2cPolicy::YarpPo2cPolicy(const PolicyDeps& deps)
      : servers_(deps.servers), state_(deps.state),
        rng_(derive_seed(deps.seed, seed_stream::kPolicy)), samples_(deps.servers->size()),
        poll_ms_(deps.yarp_poll_ms),
        probes_per_query_(std::min(deps.probe.r_probe, double(deps.servers->size()))),
        idle_seconds_(std::chrono::duration<double>(deps.probe.idle_probe_interval).count()) {
    poller_ = std::make_unique<PolicyPoller>(*servers_, deps.transport, false,
        [this](int server, const wire::Frame* frame) {
          // A failed refresh leaves the previous sample usable until its TTL.
          if (!frame) return;
          wire::ProbeResp response;
          if (wire::decode_payload(frame->payload, response))
            on_probe(server, response.rif);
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

  void YarpPo2cPolicy::on_probe(int server, uint32_t rif, clock_utils::TimePoint now) {
    std::lock_guard<std::mutex> lk(mu_);
    if (server >= 0 && server < static_cast<int>(samples_.size()))
      samples_[server] = {rif, now, true};
  }

  int YarpPo2cPolicy::select() {
    const auto now = clock_utils::now();
    auto healthy = healthy_indices(*state_, now);
    if (healthy.empty()) return -1;
    std::lock_guard<std::mutex> lk(mu_);
    if (healthy.size() == 1) return healthy[0];
    auto pair = sample_without_replacement(healthy.size(), 2, rng_);
    int a = healthy[pair[0]], b = healthy[pair[1]];
    const auto& x = samples_[a];
    const auto& y = samples_[b];
    if (!x.valid || !y.valid || now - x.received > std::chrono::seconds(2) ||
        now - y.received > std::chrono::seconds(2))
      return pick_uniform(healthy, rng_);
    if (x.rif == y.rif) {
      std::uniform_int_distribution<int> coin(0, 1);
      return coin(rng_) ? a : b;
    }
    return x.rif < y.rif ? a : b;
  }
}
