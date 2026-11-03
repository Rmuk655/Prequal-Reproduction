#include "policies.h"

#include <algorithm>
#include <cmath>
#include <stdexcept>
#include "candidate_selection.h"

namespace lb {
  namespace { constexpr double kMinWeight = 1e-6; }

  WrrPolicy::WrrPolicy(const PolicyDeps& deps, clock_utils::Duration interval)
      : servers_(deps.servers), state_(deps.state), dynamic_(deps.wrr_dynamic),
        weight_mode_(deps.wrr_weight_mode),
        interval_(std::chrono::duration_cast<clock_utils::Duration>(interval * deps.control_time_scale)),
        report_ms_(deps.wrr_report_ms),
        probes_per_query_(std::min(deps.probe.r_probe, double(deps.servers->size()))),
        control_time_scale_(deps.control_time_scale),
        idle_interval_(deps.probe.idle_probe_interval),
        last_recompute_(clock_utils::now()) {
    if (weight_mode_ != "cpu" && weight_mode_ != "latency")
      throw std::invalid_argument("wrr_weight_mode must be cpu or latency");
    if (!std::isfinite(deps.wrr_report_ms) || deps.wrr_report_ms < 0 ||
        deps.wrr_report_ms > 86'400'000)
      throw std::invalid_argument("wrr_report_ms must be in [0, 86400000]");
    telemetry_max_age_ = std::chrono::duration_cast<clock_utils::Duration>(
        std::chrono::duration<double, std::milli>(
            std::max(2000. * control_time_scale_, 3 * deps.wrr_report_ms)));
    for (const auto& s : *servers_) static_weights_.push_back(std::max(s.weight, kMinWeight));
    weights_ = static_weights_;
    current_.assign(servers_->size(), 0.0);
    weight_reports_.resize(servers_->size());
    samples_.resize(servers_->size());
    prev_ok_.assign(servers_->size(), 0);
    prev_err_.assign(servers_->size(), 0);
    success_rate_.assign(servers_->size(), 1);
    poller_ = std::make_unique<PolicyPoller>(*servers_, deps.transport, true,
        [this](int server, const wire::Frame* frame, clock_utils::TimePoint) {
          if (!frame) {
            std::lock_guard<std::mutex> lk(mu_);
            samples_[server] = {};
          } else {
            wire::TelemetryResp sample;
            if (wire::decode_payload(frame->payload, sample)) on_telemetry(server, sample);
          }
        }, static_cast<int>(std::ceil(50 * control_time_scale_)));
    if (report_ms_ > 0) poller_->set_interval(report_ms_);
    else on_rate(0);
  }
  WrrPolicy::~WrrPolicy() { stop(); }
  void WrrPolicy::start() { if (dynamic_ && weight_mode_ == "cpu") poller_->start(); }
  void WrrPolicy::stop() { poller_->stop(); }
  ProbeStats WrrPolicy::telemetry_stats() const { return poller_->stats(); }
  void WrrPolicy::on_rate(double qps) {
    if (report_ms_ != 0) return;
    const double interval = PolicyPoller::matched_interval_ms(
        servers_->size(), qps, probes_per_query_, idle_interval_);
    {
      std::lock_guard<std::mutex> lk(mu_);
      telemetry_max_age_ = std::chrono::duration_cast<clock_utils::Duration>(
          std::chrono::duration<double, std::milli>(
              std::max(2000. * control_time_scale_, 3 * interval)));
    }
    poller_->set_interval(interval);
  }

  void WrrPolicy::on_telemetry(int server, const wire::TelemetryResp& value,
                              clock_utils::TimePoint now) {
    std::lock_guard<std::mutex> lk(mu_);
    auto& sample = samples_.at(static_cast<size_t>(server));
    const auto& prev = sample.previous;
    sample.raw_weight = 0;
    sample.valid_weight = false;
    if (sample.baseline && value.completed >= prev.completed && value.cpu_us >= prev.cpu_us &&
        value.elapsed_us > prev.elapsed_us && value.allocation_ppm > 0) {
      // Counters are cumulative microseconds. CPU/elapsed is physical worker
      // CPU use; divide by allocated cores (ppm / 1e6) for normalized use.
      // Only successful completions contribute to backend QPS.
      const double elapsed = static_cast<double>(value.elapsed_us - prev.elapsed_us);
      const double cpu = static_cast<double>(value.cpu_us - prev.cpu_us);
      const double qps = static_cast<double>(value.completed - prev.completed) * 1e6 / elapsed;
      const double utilization = cpu / elapsed / (value.allocation_ppm / 1e6);
      if (cpu > 0 && std::isfinite(utilization) && utilization > 0) {
        sample.raw_weight = qps / utilization;
        sample.valid_weight = std::isfinite(sample.raw_weight);
      }
    }
    sample.previous = value;
    sample.baseline = true;
    sample.received = now;
  }

  std::vector<double> WrrPolicy::weights() const {
    std::lock_guard<std::mutex> lk(mu_);
    return weights_;
  }
  void WrrPolicy::recompute_weights(clock_utils::TimePoint now) {
    std::lock_guard<std::mutex> lk(mu_);
    if (dynamic_) recompute_locked(now);
  }
  void WrrPolicy::recompute_locked(clock_utils::TimePoint now) {
    last_recompute_ = now;
    if (weight_mode_ == "latency") {
      recompute_latency_locked();
      return;
    }
    double raw_sum = 0, static_sum = 0;
    auto valid = [this, now](const Sample& s) {
      return s.valid_weight &&
             now - s.received <= telemetry_max_age_;
    };
    for (size_t i = 0; i < samples_.size(); ++i) {
      if (!valid(samples_[i])) continue;
      raw_sum += samples_[i].raw_weight;
      static_sum += static_weights_[i];
    }
    for (size_t i = 0; i < samples_.size(); ++i) {
      weights_[i] = valid(samples_[i])
          ? (raw_sum > 0 ? std::max(kMinWeight, samples_[i].raw_weight * static_sum / raw_sum)
                         : kMinWeight)
          : static_weights_[i];
      weight_reports_[i] = valid(samples_[i]) ? samples_[i].received : clock_utils::TimePoint{};
    }
  }

  void WrrPolicy::recompute_latency_locked() {
    // Legacy feedback: success fraction in the latest completion window,
    // divided by client-observed latency. No new completions lets the success
    // estimate recover halfway toward 1, so a previously failing server retries.
    std::vector<double> raw(servers_->size(), 0);
    double raw_sum = 0, static_sum = 0;
    for (size_t i = 0; i < servers_->size(); ++i) {
      const auto ok = state_->successes(static_cast<int>(i));
      const auto err = state_->errors(static_cast<int>(i));
      const auto d_ok = ok >= prev_ok_[i] ? ok - prev_ok_[i] : 0;
      const auto d_err = err >= prev_err_[i] ? err - prev_err_[i] : 0;
      prev_ok_[i] = ok;
      prev_err_[i] = err;
      success_rate_[i] = d_ok + d_err > 0
          ? static_cast<double>(d_ok) / static_cast<double>(d_ok + d_err)
          : 0.5 * (success_rate_[i] + 1);
      if (!state_->has_latency(static_cast<int>(i))) continue;
      raw[i] = std::max(success_rate_[i], 0.01) /
               std::max(state_->ewma_latency_us(static_cast<int>(i)), 1.0);
      raw_sum += raw[i];
      static_sum += static_weights_[i];
    }
    for (size_t i = 0; i < servers_->size(); ++i)
      weights_[i] = raw[i] > 0 && raw_sum > 0
          ? std::max(kMinWeight, raw[i] * static_sum / raw_sum)
          : static_weights_[i];
  }
  int WrrPolicy::select() {
    return select_observed(nullptr);
  }
  int WrrPolicy::select_observed(SelectionInfo* info) {
    if (info) *info = {};
    const auto now = clock_utils::now();
    auto healthy = healthy_indices(*state_, now);
    if (healthy.empty()) return -1;
    std::lock_guard<std::mutex> lk(mu_);
    if (dynamic_ && now - last_recompute_ >= interval_) recompute_locked(now);
    double total = 0, squares = 0;
    int best = -1;
    for (int i : healthy) {
      current_[i] += weights_[i];
      total += weights_[i];
      if (info) squares += weights_[i] * weights_[i];
      if (best < 0 || current_[i] > current_[best]) best = i;
    }
    current_[best] -= total;
    if (info) {
      info->wrr_selected_weight = weights_[best];
      info->wrr_selected_weight_share = weights_[best] / total;
      info->wrr_weights_cv = std::sqrt(std::max(0., healthy.size() * squares / (total * total) - 1));
      if (dynamic_ && weight_mode_ == "cpu") {
        const auto observed = clock_utils::now();
        if (samples_[best].baseline)
          info->wrr_telemetry_age_us = std::chrono::duration_cast<std::chrono::microseconds>(
              observed - samples_[best].received).count();
        const auto report = weight_reports_[best];
        info->wrr_static_fallback = report == clock_utils::TimePoint{};
        if (!info->wrr_static_fallback)
          info->wrr_weight_report_age_us = std::chrono::duration_cast<std::chrono::microseconds>(
              observed - report).count();
      }
    }
    return best;
  }
}
