#include "policy_poller.h"

#include <cerrno>
#include <cmath>
#include <fcntl.h>
#include <poll.h>
#include <stdexcept>

namespace lb {
  namespace {
    bool exchange(transport::Connection& conn, const wire::Frame& request,
                  wire::Frame& response, bool telemetry, int timeout_ms) {
      auto end = clock_utils::now() + std::chrono::milliseconds(timeout_ms);
      auto wait = [&](short events) {
        int ms = static_cast<int>(std::chrono::duration_cast<std::chrono::milliseconds>(
            end - clock_utils::now()).count());
        if (ms <= 0) return false;
        pollfd p{conn.fd(), events, 0};
        return ::poll(&p, 1, ms) > 0 && (p.revents & events);
      };
      auto bytes = wire::encode_frame(request);
      size_t offset = 0;
      while (offset < bytes.size()) {
        if (!wait(POLLOUT)) return false;
        auto n = conn.send(bytes.data() + offset, bytes.size() - offset);
        if (n < 0 && (errno == EAGAIN || errno == EINTR)) continue;
        if (n <= 0) return false;
        offset += static_cast<size_t>(n);
      }
      bytes.clear();
      const size_t expected = wire::kHeaderSize +
          (telemetry ? wire::kTelemetryRespSize : wire::kProbeRespSize);
      while (bytes.size() < expected) {
        if (!wait(POLLIN)) return false;
        uint8_t buf[64];
        auto n = conn.recv(buf, expected - bytes.size());
        if (n < 0 && (errno == EAGAIN || errno == EINTR)) continue;
        if (n <= 0) return false;
        bytes.insert(bytes.end(), buf, buf + n);
        if (bytes.size() >= wire::kHeaderSize) {
          wire::FrameHeader header;
          if (!wire::decode_header(bytes.data(), bytes.size(), header) ||
              header.payload_len + wire::kHeaderSize != expected ||
              header.request_id != request.request_id ||
              header.type != (telemetry ? wire::MsgType::TELEMETRY_RESP
                                       : wire::MsgType::PROBE_RESP)) return false;
        }
      }
      size_t consumed = 0;
      if (wire::try_parse_frame(bytes.data(), bytes.size(), response, consumed) !=
          wire::ParseResult::OK) return false;
      wire::TelemetryResp t;
      wire::ProbeResp p;
      return telemetry ? wire::decode_payload(response.payload, t)
                       : wire::decode_payload(response.payload, p);
    }
  }

  PolicyPoller::PolicyPoller(const std::vector<ServerInfo>& servers,
                           std::shared_ptr<transport::Transport> transport,
                           bool telemetry, Callback callback, int timeout_ms)
      : servers_(servers), transport_(std::move(transport)), telemetry_(telemetry),
        callback_(std::move(callback)), timeout_ms_(timeout_ms) {
    if (timeout_ms_ <= 0 || timeout_ms_ > 86400000)
      throw std::invalid_argument("poll timeout must be in 1..86400000 ms");
  }
  PolicyPoller::~PolicyPoller() { stop(); }
  void PolicyPoller::start() {
    if (!stopping_.exchange(false)) return;
    thread_ = std::thread([this] { run(); });
  }
  void PolicyPoller::stop() {
    {
      std::lock_guard<std::mutex> lk(mu_);
      stopping_ = true;
    }
    cv_.notify_all();
    if (thread_.joinable()) thread_.join();
  }
  ProbeStats PolicyPoller::stats() const {
    return {sent_.load(), received_.load(), failed_.load()};
  }
  double PolicyPoller::matched_interval_ms(size_t servers, double qps, double probes_per_query,
                                           clock_utils::Duration idle_interval) {
    if (!std::isfinite(qps) || qps < 0)
      throw std::runtime_error("client QPS must be finite and nonnegative");
    double reports = probes_per_query * qps;
    const double idle = std::chrono::duration<double>(idle_interval).count();
    if (idle > 0) {
      const double x = qps * idle;
      reports += qps > 0 ? qps * std::exp(-x) / -std::expm1(-x) : 1 / idle;
    }
    return reports > 0 ? 1000 * servers / reports : 0;
  }
  void PolicyPoller::set_interval(double milliseconds) {
    if (!std::isfinite(milliseconds) || milliseconds < 0 || milliseconds > 86'400'000)
      throw std::runtime_error("poll interval must be in [0, 86400000] ms");
    const auto interval = std::chrono::duration_cast<clock_utils::Duration>(
        std::chrono::duration<double, std::milli>(milliseconds));
    if (milliseconds > 0 && interval <= clock_utils::Duration::zero())
      throw std::runtime_error("poll interval is below clock resolution");
    std::lock_guard<std::mutex> lk(mu_);
    if (interval_ == interval) return;
    interval_ = interval;
    cv_.notify_all();
  }
  void PolicyPoller::run() {
    // Cache updates happen here, never in select(). Failed/malformed replies
    // discard the connection so a late reply cannot become the next sample.
    std::vector<std::unique_ptr<transport::Connection>> connections(servers_.size());
    uint64_t id = 0;
    while (!stopping_) {
      std::unique_lock<std::mutex> lk(mu_);
      cv_.wait(lk, [this] { return stopping_ || interval_ > clock_utils::Duration::zero(); });
      if (stopping_) break;
      const auto cycle_start = clock_utils::now();
      lk.unlock();
      for (size_t i = 0; i < servers_.size() && !stopping_; ++i) {
        auto& conn = connections[i];
        if (!conn) {
          callback_(static_cast<int>(i), nullptr, clock_utils::now()); // reset on reconnect
          if (transport_) conn = transport_->connect_timeout(servers_[i].endpoint, timeout_ms_);
          if (conn) {
            int flags = fcntl(conn->fd(), F_GETFL, 0);
            if (flags < 0 || fcntl(conn->fd(), F_SETFL, flags | O_NONBLOCK) < 0) conn.reset();
          }
        }
        if (!conn) { ++failed_; continue; }
        ++sent_;
        auto request = telemetry_ ? wire::make_telemetry(++id) : wire::make_probe(++id);
        wire::Frame response;
        const auto began = clock_utils::now();
        if (!exchange(*conn, request, response, telemetry_, timeout_ms_)) {
          ++failed_;
          conn.reset();
          callback_(static_cast<int>(i), nullptr, began);
          continue;
        }
        ++received_;
        callback_(static_cast<int>(i), &response, began);
      }
      lk.lock();
      // Recompute the deadline after a rate change, without issuing an extra
      // full round for every update of a smoothly varying load.
      while (!stopping_ && interval_ > clock_utils::Duration::zero() &&
             clock_utils::now() < cycle_start + interval_)
        cv_.wait_until(lk, cycle_start + interval_);
    }
  }
}
