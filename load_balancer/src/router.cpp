#include "router.h"

#include <cmath>
#include <limits>
#include <stdexcept>
#include <utility>

namespace lb {

  namespace {

    std::vector<ServerInfo> non_empty(std::vector<ServerInfo> servers) {
      if (servers.empty()) throw std::invalid_argument("Router: empty server list");
      return servers;
    }

    ServerStateParams state_params(const RouterConfig& cfg) {
      ServerStateParams p;
      p.ewma_alpha = cfg.ewma_alpha;
      p.unhealthy_after = cfg.unhealthy_after;
      p.cooldown = cfg.cooldown;
      return p;
    }

    // Range checks: a typo like r_probe=-3 should fail loudly at startup, not
    // silently disable probing.
    void require(bool ok, const std::string& what) {
      if (!ok) throw std::runtime_error("config: " + what);
    }

    // Upper bounds: far beyond any sensible setting, but small enough that the
    // arithmetic downstream (accumulators, size_t casts, ns Durations) is safe.
    constexpr double kMaxRate = 1000.0;              // r_probe, r_remove per query
    constexpr int64_t kMaxMs = 24LL * 3600 * 1000;   // 1 day, for every *_ms key
    constexpr int64_t kMaxPoolSize = 1'000'000;

    clock_utils::Duration ms(int64_t v) {
      return std::chrono::duration_cast<clock_utils::Duration>(std::chrono::milliseconds(v));
    }

  }  // namespace

  RouterConfig from_config(const config::Config& cfg) {
    RouterConfig rc;
    rc.policy = cfg.get_string("policy", rc.policy);
    rc.control_time_scale = cfg.get_double("control_time_scale", 1);
    require(std::isfinite(rc.control_time_scale) && rc.control_time_scale > 0 &&
            rc.control_time_scale <= 86400, "control_time_scale must be in (0,86400]");
    const auto scaled_ms = [&](double value) {
      return std::chrono::duration_cast<clock_utils::Duration>(
          std::chrono::duration<double, std::milli>(value * rc.control_time_scale));
    };
    rc.pool.history_window = scaled_ms(1000);
    rc.probe.min_backoff = scaled_ms(10);
    rc.probe.max_backoff = scaled_ms(1000);

    rc.pool.q_rif = cfg.get_double("q_rif", rc.pool.q_rif);
    rc.pool.hcl_inclusive = cfg.get_bool("hcl_inclusive", false);
    double r_probe = cfg.get_double("r_probe", rc.probe.r_probe);
    rc.pool.r_probe = r_probe;
    rc.probe.r_probe = r_probe;
    rc.pool.r_remove = cfg.get_double("r_remove", rc.pool.r_remove);
    rc.pool.delta = cfg.get_double("delta", rc.pool.delta);

    int64_t pool_size = cfg.get_int("pool_size", static_cast<int64_t>(rc.pool.max_size));
    int64_t min_select = cfg.get_int("min_select_size", static_cast<int64_t>(rc.pool.min_select_size));
    int64_t max_age_ms = cfg.get_int("probe_max_age_ms", 1000);
    int64_t timeout_ms = cfg.get_int("probe_timeout_ms", 50);
    int64_t idle_ms = cfg.get_int("idle_probe_ms", 100);
    int64_t cooldown_ms = cfg.get_int("cooldown_ms", 1000);
    int64_t unhealthy_after = cfg.get_int("unhealthy_after", rc.unhealthy_after);

    const std::string ms_range = " (at most " + std::to_string(kMaxMs) + ", i.e. 1 day)";
    require(rc.pool.q_rif >= 0.0 && rc.pool.q_rif <= 1.0, "q_rif must be in [0, 1]");
    require(std::isfinite(r_probe) && r_probe >= 0.0 && r_probe <= kMaxRate,
            "r_probe must be in [0, 1000]");
    require(std::isfinite(rc.pool.r_remove) && rc.pool.r_remove >= 0.0 && rc.pool.r_remove <= kMaxRate,
            "r_remove must be in [0, 1000]");
    require(std::isfinite(rc.pool.delta) && rc.pool.delta >= 0.0, "delta must be >= 0");
    require(pool_size >= 1 && pool_size <= kMaxPoolSize, "pool_size must be in [1, 1000000]");
    require(min_select >= 1 && min_select <= kMaxPoolSize, "min_select_size must be in [1, 1000000]");
    require(max_age_ms > 0 && max_age_ms <= kMaxMs, "probe_max_age_ms must be > 0" + ms_range);
    require(timeout_ms > 0 && timeout_ms <= kMaxMs, "probe_timeout_ms must be > 0" + ms_range);
    require(idle_ms >= 0 && idle_ms <= kMaxMs,
            "idle_probe_ms must be >= 0 (0 disables idle probing)" + ms_range);
    require(cooldown_ms >= 0 && cooldown_ms <= kMaxMs, "cooldown_ms must be >= 0" + ms_range);
    require(unhealthy_after >= 1, "unhealthy_after must be >= 1");

    rc.pool.max_size = static_cast<size_t>(pool_size);
    rc.pool.min_select_size = static_cast<size_t>(min_select);
    rc.pool.max_age = ms(max_age_ms);
    rc.probe.probe_timeout = ms(timeout_ms);
    rc.probe.add_rtt = cfg.get_bool("probe_add_rtt", false);
    rc.probe.idle_probe_interval = ms(idle_ms);

    uint64_t seed = static_cast<uint64_t>(cfg.get_int("seed", static_cast<int64_t>(rc.seed)));
    rc.seed = seed;
    rc.probe.seed = seed;

    rc.ewma_alpha = cfg.get_double("ewma_alpha", rc.ewma_alpha);
    require(rc.ewma_alpha > 0.0 && rc.ewma_alpha <= 1.0, "ewma_alpha must be in (0, 1]");
    rc.unhealthy_after = static_cast<int>(unhealthy_after);
    rc.cooldown = scaled_ms(cooldown_ms);
    rc.wrr_dynamic = cfg.get_bool("wrr_dynamic", rc.wrr_dynamic);
    rc.wrr_weight_mode = cfg.get_string("wrr_weight_mode", rc.wrr_weight_mode);
    rc.wrr_report_ms = cfg.get_double("wrr_report_ms", rc.wrr_report_ms);
    require(std::isfinite(rc.wrr_report_ms) && rc.wrr_report_ms >= 0 &&
            rc.wrr_report_ms <= kMaxMs, "wrr_report_ms must be in [0, 86400000]");
    require(rc.wrr_weight_mode == "cpu" || rc.wrr_weight_mode == "latency",
            "wrr_weight_mode must be cpu or latency");
    rc.linear_alpha_us = cfg.get_double("linear_alpha_us", rc.linear_alpha_us);
    rc.linear_lambda = cfg.get_double("linear_lambda", rc.linear_lambda);
    rc.c3_beta = cfg.get_double("c3_beta", rc.c3_beta);
    rc.yarp_poll_ms = cfg.get_double("yarp_poll_ms", rc.yarp_poll_ms);
    int64_t clients = cfg.get_int("num_clients", rc.num_clients);
    require(std::isfinite(rc.linear_alpha_us) && rc.linear_alpha_us > 0,
            "linear_alpha_us must be finite and > 0");
    require(std::isfinite(rc.linear_lambda) && rc.linear_lambda >= 0 && rc.linear_lambda <= 1,
            "linear_lambda must be in [0, 1]");
    require(std::isfinite(rc.c3_beta) && rc.c3_beta > 0 && rc.c3_beta <= 1,
            "c3_beta must be in (0, 1]");
    require(std::isfinite(rc.yarp_poll_ms) && rc.yarp_poll_ms >= 0 &&
            rc.yarp_poll_ms <= kMaxMs, "yarp_poll_ms must be in [0, 86400000]");
    require(clients > 0 && clients <= std::numeric_limits<int>::max(),
            "num_clients must be in [1, INT_MAX]");
    rc.num_clients = static_cast<int>(clients);
    return rc;
  }

  Router::Router(std::vector<ServerInfo> servers, RouterConfig cfg,
                 std::shared_ptr<transport::Transport> transport)
      : servers_(non_empty(std::move(servers))),
        cfg_(std::move(cfg)),
        transport_(transport ? std::move(transport)
                             : std::shared_ptr<transport::Transport>(transport::make_tcp())),
        state_(servers_.size(), state_params(cfg_)) {
    cfg_.pool.num_servers = servers_.size();
    policies_[cfg_.policy] = create_policy(cfg_.policy);
    policy_ = policies_.at(cfg_.policy).get();
  }

  std::unique_ptr<Policy> Router::create_policy(const std::string& name) {
    PolicyDeps deps;
    deps.servers = &servers_;
    deps.state = &state_;
    deps.transport = transport_;
    deps.pool = cfg_.pool;
    deps.probe = cfg_.probe;
    deps.seed = cfg_.seed;
    deps.wrr_dynamic = cfg_.wrr_dynamic;
    deps.wrr_weight_mode = cfg_.wrr_weight_mode;
    deps.wrr_report_ms = cfg_.wrr_report_ms;
    deps.control_time_scale = cfg_.control_time_scale;
    deps.linear_alpha_us = cfg_.linear_alpha_us;
    deps.linear_lambda = cfg_.linear_lambda;
    deps.num_clients = cfg_.num_clients;
    deps.c3_beta = cfg_.c3_beta;
    deps.yarp_poll_ms = cfg_.yarp_poll_ms;
    return make_policy(name, deps);
  }

  Router::~Router() { stop(); }

  void Router::start() {
    std::lock_guard<std::mutex> lk(policy_mu_);
    if (started_) return;
    policy_->start();
    started_ = true;
  }

  void Router::stop() {
    std::lock_guard<std::mutex> lk(policy_mu_);
    if (!started_) return;
    for (auto& entry : policies_) entry.second->stop();
    started_ = false;
  }

  void Router::set_policy(const std::string& name) {
    std::lock_guard<std::mutex> lk(policy_mu_);
    if (name == policy_->name()) return;
    auto it = policies_.find(name);
    if (it == policies_.end()) it = policies_.emplace(name, create_policy(name)).first;
    if (started_) {
      policy_->stop();
      it->second->start();
    }
    policy_ = it->second.get();
  }

  void Router::on_rate(double qps) {
    require(std::isfinite(qps) && qps >= 0, "client QPS must be finite and nonnegative");
    std::lock_guard<std::mutex> lk(policy_mu_);
    policy_->on_rate(qps);
  }

  int Router::route(SelectionInfo* info) {
    std::lock_guard<std::mutex> lk(policy_mu_);
    return info ? policy_->select_observed(info) : policy_->select();
  }

  // Out-of-range indices (e.g. -1 from route() with nothing to pick) are
  // ignored, so callers can pair on_send/on_complete unconditionally.
  void Router::on_send(int server) {
    if (server < 0 || static_cast<size_t>(server) >= servers_.size()) return;
    std::lock_guard<std::mutex> lk(policy_mu_);
    state_.on_send(server);
    policy_->on_send(server);
  }

  void Router::on_complete(int server, double latency_us, bool ok, double rpc_us,
                           double server_us, double service_us, const std::string& dispatch_policy) {
    if (server < 0 || static_cast<size_t>(server) >= servers_.size()) return;
    std::lock_guard<std::mutex> lk(policy_mu_);
    state_.on_complete(server, latency_us, ok);
    Policy* owner = policy_;
    if (!dispatch_policy.empty()) owner = policies_.at(dispatch_policy).get();
    owner->on_complete(server, latency_us, ok);
    if (ok) owner->on_response(server, rpc_us, server_us, service_us);
  }

  std::string Router::policy_name() const {
    std::lock_guard<std::mutex> lk(policy_mu_);
    return policy_->name();
  }

  ProbeStats Router::probe_stats() const {
    std::lock_guard<std::mutex> lk(policy_mu_);
    ProbeStats total;
    for (const auto& entry : policies_) {
      const auto s = entry.second->probe_stats();
      total.sent += s.sent;
      total.received += s.received;
      total.failed += s.failed;
    }
    return total;
  }

  ProbeStats Router::telemetry_stats() const {
    std::lock_guard<std::mutex> lk(policy_mu_);
    ProbeStats total;
    for (const auto& entry : policies_) {
      const auto s = entry.second->telemetry_stats();
      total.sent += s.sent;
      total.received += s.received;
      total.failed += s.failed;
    }
    return total;
  }

}
