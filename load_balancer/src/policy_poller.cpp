#include "policy_poller.h"

#include <cerrno>
#include <fcntl.h>
#include <poll.h>

namespace lb {
  namespace {
    bool exchange(transport::Connection& conn, const wire::Frame& request,
                  wire::Frame& response, bool telemetry) {
      auto end = clock_utils::now() + std::chrono::milliseconds(50);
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
                           bool telemetry, Callback callback)
      : servers_(servers), transport_(std::move(transport)), telemetry_(telemetry),
        callback_(std::move(callback)) {}
  PolicyPoller::~PolicyPoller() { stop(); }
  void PolicyPoller::start() {
    if (!stopping_.exchange(false)) return;
    thread_ = std::thread([this] { run(); });
  }
  void PolicyPoller::stop() {
    stopping_ = true;
    cv_.notify_all();
    if (thread_.joinable()) thread_.join();
  }
  ProbeStats PolicyPoller::stats() const {
    return {sent_.load(), received_.load(), failed_.load()};
  }
  void PolicyPoller::run() {
    // Cache updates happen here, never in select(). Failed/malformed replies
    // discard the connection so a late reply cannot become the next sample.
    std::vector<std::unique_ptr<transport::Connection>> connections(servers_.size());
    uint64_t id = 0;
    while (!stopping_) {
      const auto next = clock_utils::now() + std::chrono::milliseconds(500);
      for (size_t i = 0; i < servers_.size() && !stopping_; ++i) {
        auto& conn = connections[i];
        if (!conn) {
          callback_(static_cast<int>(i), nullptr); // reset cumulative baselines on reconnect
          if (transport_) conn = transport_->connect_timeout(servers_[i].endpoint, 50);
          if (conn) {
            int flags = fcntl(conn->fd(), F_GETFL, 0);
            if (flags < 0 || fcntl(conn->fd(), F_SETFL, flags | O_NONBLOCK) < 0) conn.reset();
          }
        }
        if (!conn) { ++failed_; continue; }
        ++sent_;
        auto request = telemetry_ ? wire::make_telemetry(++id) : wire::make_probe(++id);
        wire::Frame response;
        if (!exchange(*conn, request, response, telemetry_)) {
          ++failed_;
          conn.reset();
          callback_(static_cast<int>(i), nullptr);
          continue;
        }
        ++received_;
        callback_(static_cast<int>(i), &response);
      }
      std::unique_lock<std::mutex> lk(mu_);
      cv_.wait_until(lk, next, [this] { return stopping_.load(); });
    }
  }
}
