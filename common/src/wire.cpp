#include "wire.h"

#include <cerrno>
#include <chrono>
#include <poll.h>

namespace wire {

  bool valid_type(uint8_t t) {
    return t >= static_cast<uint8_t>(MsgType::QUERY) &&
           t <= static_cast<uint8_t>(MsgType::TELEMETRY_RESP);
  }

  const char* to_string(MsgType t) {
    switch (t) {
      case MsgType::QUERY: return "QUERY";
      case MsgType::QUERY_RESP: return "QUERY_RESP";
      case MsgType::PROBE: return "PROBE";
      case MsgType::PROBE_RESP: return "PROBE_RESP";
      case MsgType::HEALTH: return "HEALTH";
      case MsgType::HEALTH_RESP: return "HEALTH_RESP";
      case MsgType::TELEMETRY: return "TELEMETRY";
      case MsgType::TELEMETRY_RESP: return "TELEMETRY_RESP";
    }
    return "UNKNOWN";
  }

  // ---- big-endian primitives ----
  // Explicit shifts instead of htonl/htobe64: portable and independent of host order.

  void put_u8(std::vector<uint8_t>& out, uint8_t v) { out.push_back(v); }

  void put_u32(std::vector<uint8_t>& out, uint32_t v) {
    for (int shift = 24; shift >= 0; shift -= 8) out.push_back(static_cast<uint8_t>(v >> shift));
  }

  void put_u64(std::vector<uint8_t>& out, uint64_t v) {
    for (int shift = 56; shift >= 0; shift -= 8) out.push_back(static_cast<uint8_t>(v >> shift));
  }

  uint32_t get_u32(const uint8_t* p) {
    uint32_t v = 0;
    for (int i = 0; i < 4; ++i) v = (v << 8) | p[i];
    return v;
  }

  uint64_t get_u64(const uint8_t* p) {
    uint64_t v = 0;
    for (int i = 0; i < 8; ++i) v = (v << 8) | p[i];
    return v;
  }

  // ---- header ----

  void encode_header(const FrameHeader& h, uint8_t out[kHeaderSize]) {
    out[0] = static_cast<uint8_t>(h.type);
    for (int i = 0; i < 8; ++i) out[1 + i] = static_cast<uint8_t>(h.request_id >> (56 - 8 * i));
    for (int i = 0; i < 4; ++i) out[9 + i] = static_cast<uint8_t>(h.payload_len >> (24 - 8 * i));
  }

  bool decode_header(const uint8_t* buf, size_t len, FrameHeader& out) {
    if (buf == nullptr || len < kHeaderSize) return false;
    if (!valid_type(buf[0])) return false;
    uint32_t plen = get_u32(buf + 9);
    if (plen > kMaxPayload) return false;
    out.type = static_cast<MsgType>(buf[0]);
    out.request_id = get_u64(buf + 1);
    out.payload_len = plen;
    return true;
  }

  // ---- payload append / encode ----

  void append_payload(std::vector<uint8_t>& out, const Query& m) { put_u64(out, m.cost); }

  void append_payload(std::vector<uint8_t>& out, const QueryResp& m) {
    put_u8(out, static_cast<uint8_t>(m.status));
    put_u64(out, m.server_latency_us);
    put_u32(out, m.rif_at_admission);
    put_u64(out, m.service_time_us);
  }

  void append_payload(std::vector<uint8_t>& out, const ProbeResp& m) {
    put_u32(out, m.rif);
    put_u64(out, m.latency_us);
    if (m.latency_stale) put_u8(out, 1);
  }

  void append_payload(std::vector<uint8_t>& out, const HealthResp& m) {
    put_u8(out, m.healthy ? 1 : 0);
  }

  void append_payload(std::vector<uint8_t>& out, const TelemetryResp& m) {
    put_u64(out, m.completed);
    put_u64(out, m.cpu_us);
    put_u64(out, m.elapsed_us);
    put_u32(out, m.rif);
    put_u32(out, m.allocation_ppm);
  }

  namespace {
    template <typename T>
    std::vector<uint8_t> encode_with_reserve(const T& m, size_t size) {
      std::vector<uint8_t> out;
      out.reserve(size);
      append_payload(out, m);
      return out;
    }
  }

  std::vector<uint8_t> encode_payload(const Query& m) { return encode_with_reserve(m, kQuerySize); }
  std::vector<uint8_t> encode_payload(const QueryResp& m) { return encode_with_reserve(m, kQueryRespSize); }
  std::vector<uint8_t> encode_payload(const ProbeResp& m) { return encode_with_reserve(m, kProbeRespSize); }
  std::vector<uint8_t> encode_payload(const HealthResp& m) { return encode_with_reserve(m, kHealthRespSize); }
  std::vector<uint8_t> encode_payload(const TelemetryResp& m) { return encode_with_reserve(m, kTelemetryRespSize); }

  // ---- payload decode ----

  bool decode_payload(const std::vector<uint8_t>& in, Query& out) {
    if (in.size() != kQuerySize) return false;
    out.cost = get_u64(in.data());
    return true;
  }

  bool decode_payload(const std::vector<uint8_t>& in, QueryResp& out) {
    if (in.size() != kQueryRespSize) return false;
    if (in[0] > static_cast<uint8_t>(Status::OVERLOADED)) return false;
    out.status = static_cast<Status>(in[0]);
    out.server_latency_us = get_u64(in.data() + 1);
    out.rif_at_admission = get_u32(in.data() + 9);
    out.service_time_us = get_u64(in.data() + 13);
    return true;
  }

  bool decode_payload(const std::vector<uint8_t>& in, ProbeResp& out) {
    if (in.size() != kProbeRespSize &&
        (in.size() != kProbeRespSize + 1 || in[kProbeRespSize] != 1)) return false;
    out.rif = get_u32(in.data());
    out.latency_us = get_u64(in.data() + 4);
    out.latency_stale = in.size() == kProbeRespSize + 1;
    return true;
  }

  bool decode_payload(const std::vector<uint8_t>& in, HealthResp& out) {
    if (in.size() != kHealthRespSize) return false;
    if (in[0] > 1) return false;
    out.healthy = in[0] == 1;
    return true;
  }

  bool decode_payload(const std::vector<uint8_t>& in, TelemetryResp& out) {
    if (in.size() != kTelemetryRespSize) return false;
    out.completed = get_u64(in.data());
    out.cpu_us = get_u64(in.data() + 8);
    out.elapsed_us = get_u64(in.data() + 16);
    out.rif = get_u32(in.data() + 24);
    out.allocation_ppm = get_u32(in.data() + 28);
    return true;
  }

  // ---- whole frames ----

  void append_frame(std::vector<uint8_t>& out, const Frame& f) {
    FrameHeader h;
    h.type = f.type;
    h.request_id = f.request_id;
    h.payload_len = static_cast<uint32_t>(f.payload.size());
    uint8_t hdr[kHeaderSize];
    encode_header(h, hdr);
    out.insert(out.end(), hdr, hdr + kHeaderSize);
    out.insert(out.end(), f.payload.begin(), f.payload.end());
  }

  std::vector<uint8_t> encode_frame(const Frame& f) {
    std::vector<uint8_t> out;
    out.reserve(kHeaderSize + f.payload.size());
    append_frame(out, f);
    return out;
  }

  ParseResult try_parse_frame(const uint8_t* buf, size_t len, Frame& out, size_t& consumed) {
    consumed = 0;
    if (len < kHeaderSize) return ParseResult::NEED_MORE;
    FrameHeader h;
    if (!decode_header(buf, len, h)) return ParseResult::MALFORMED;
    size_t total = kHeaderSize + h.payload_len;
    if (len < total) return ParseResult::NEED_MORE;
    out.type = h.type;
    out.request_id = h.request_id;
    out.payload.assign(buf + kHeaderSize, buf + total);
    consumed = total;
    return ParseResult::OK;
  }

  // ---- builders ----

  namespace {
    Frame make_frame(MsgType type, uint64_t request_id, std::vector<uint8_t> payload = {}) {
      Frame f;
      f.type = type;
      f.request_id = request_id;
      f.payload = std::move(payload);
      return f;
    }
  }

  Frame make_query(uint64_t request_id, uint64_t cost) {
    return make_frame(MsgType::QUERY, request_id, encode_payload(Query{cost}));
  }

  Frame make_query_resp(uint64_t request_id, Status status, uint64_t server_latency_us,
                        uint32_t rif, uint64_t service) {
    return make_frame(MsgType::QUERY_RESP, request_id,
                      encode_payload(QueryResp{status, server_latency_us, rif, service}));
  }

  Frame make_probe(uint64_t request_id) { return make_frame(MsgType::PROBE, request_id); }

  Frame make_probe_resp(uint64_t request_id, uint32_t rif, uint64_t latency_us,
                        bool latency_stale) {
    return make_frame(MsgType::PROBE_RESP, request_id,
                      encode_payload(ProbeResp{rif, latency_us, latency_stale}));
  }

  Frame make_health(uint64_t request_id) { return make_frame(MsgType::HEALTH, request_id); }

  Frame make_health_resp(uint64_t request_id, bool healthy) {
    return make_frame(MsgType::HEALTH_RESP, request_id, encode_payload(HealthResp{healthy}));
  }

  Frame make_telemetry(uint64_t request_id) { return make_frame(MsgType::TELEMETRY, request_id); }

  Frame make_telemetry_resp(uint64_t request_id, const TelemetryResp& m) {
    return make_frame(MsgType::TELEMETRY_RESP, request_id, encode_payload(m));
  }

  // ---- blocking I/O ----

  bool send_frame(transport::Connection& conn, const Frame& f) {
    if (f.payload.size() > kMaxPayload) return false;
    // One buffer -> one send() for small frames, so header and payload don't
    // go out as separate segments with TCP_NODELAY on.
    std::vector<uint8_t> buf = encode_frame(f);
    return conn.send_all(buf.data(), buf.size());
  }

  bool recv_frame(transport::Connection& conn, Frame& out) {
    uint8_t hdr[kHeaderSize];
    if (!conn.recv_all(hdr, kHeaderSize)) return false;
    FrameHeader h;
    if (!decode_header(hdr, kHeaderSize, h)) return false;
    out.type = h.type;
    out.request_id = h.request_id;
    out.payload.resize(h.payload_len);
    if (h.payload_len > 0 && !conn.recv_all(out.payload.data(), h.payload_len)) return false;
    return true;
  }

  bool wait_readable(int fd, int timeout_ms) {
    if (fd < 0) return false;
    using SteadyClock = std::chrono::steady_clock;
    const auto deadline = SteadyClock::now() + std::chrono::milliseconds(timeout_ms < 0 ? 0 : timeout_ms);
    int remaining = timeout_ms;
    for (;;) {
      pollfd pfd{};
      pfd.fd = fd;
      pfd.events = POLLIN;
      int rc = ::poll(&pfd, 1, remaining);
      if (rc > 0) {
        // HUP/ERR/NVAL also mean "recv won't block" (it returns 0 or -1).
        return (pfd.revents & (POLLIN | POLLHUP | POLLERR | POLLNVAL)) != 0;
      }
      if (rc == 0) return false;
      if (errno != EINTR) return false;
      if (timeout_ms >= 0) {
        auto left = std::chrono::duration_cast<std::chrono::milliseconds>(deadline - SteadyClock::now());
        if (left.count() <= 0) return false;
        remaining = static_cast<int>(left.count());
      }
    }
  }

}
