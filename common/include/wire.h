#pragma once
#include <cstddef>
#include <cstdint>
#include <vector>

#include "transport.h"

/*
 * Wire protocol shared by the load balancer / workload generator (client side)
 * and the backend replicas. Full byte-level description: docs/protocol.md.
 *
 * Every message is a frame: a fixed 13-byte header followed by `payload_len`
 * payload bytes. All integers are big-endian (network order).
 *
 *   offset 0   uint8   type         (MsgType)
 *   offset 1   uint64  request_id   (chosen by the requester, echoed in the reply)
 *   offset 9   uint32  payload_len  (<= kMaxPayload)
 *
 * Replies carry the request_id of the request they answer, so a client can
 * pipeline many requests on one connection and match replies out of order.
 *
 * Usage Example
 *
 * #include "wire.h"
 *
 * // client: send a query, wait for its reply
 * auto conn = transport::make_tcp()->connect({"localhost", "9000"});
 * wire::send_frame(*conn, wire::make_query(42, 5000));
 * wire::Frame f;
 * if (wire::recv_frame(*conn, f) && f.type == wire::MsgType::QUERY_RESP) {
 *   wire::QueryResp r;
 *   if (wire::decode_payload(f.payload, r)) use(r.status, r.server_latency_us);
 * }
 *
 * // non-blocking reader: accumulate bytes, peel off complete frames
 * std::vector<uint8_t> buf = ...;   // bytes read so far
 * size_t used = 0, n = 0;
 * wire::Frame f;
 * while (wire::try_parse_frame(buf.data() + used, buf.size() - used, f, n) == wire::ParseResult::OK)
 *   used += n, handle(f);
 */

namespace wire {

  enum class MsgType : uint8_t {
    QUERY = 1,        // client -> backend, payload: Query
    QUERY_RESP = 2,   // backend -> client, payload: QueryResp
    PROBE = 3,        // client -> backend, empty payload
    PROBE_RESP = 4,   // backend -> client, payload: ProbeResp
    HEALTH = 5,       // client -> backend, empty payload
    HEALTH_RESP = 6,  // backend -> client, payload: HealthResp
    TELEMETRY = 7,
    TELEMETRY_RESP = 8,
  };

  enum class Status : uint8_t {
    OK = 0,
    ERROR = 1,
    OVERLOADED = 2,   // backend shed the query; client treats it as an error
  };

  constexpr size_t kHeaderSize = 13;
  // Sanity cap so a corrupt length field can't make us allocate gigabytes.
  constexpr uint32_t kMaxPayload = 1u << 20;   // 1 MiB

  // Payload sizes; ProbeResp also accepts a trailing stale marker (byte 1).
  constexpr size_t kQuerySize = 8;
  constexpr size_t kQueryRespSize = 21;
  constexpr size_t kProbeRespSize = 12;
  constexpr size_t kHealthRespSize = 1;
  constexpr size_t kTelemetryRespSize = 32;

  struct FrameHeader {
    MsgType type = MsgType::QUERY;
    uint64_t request_id = 0;
    uint32_t payload_len = 0;
  };

  struct Frame {
    MsgType type = MsgType::QUERY;
    uint64_t request_id = 0;
    std::vector<uint8_t> payload;
  };

  // ---- payloads ----

  struct Query {
    uint64_t cost = 0;               // CPU microseconds of dependency-hash work
  };

  struct QueryResp {
    Status status = Status::OK;
    uint64_t server_latency_us = 0;  // time the backend spent on the query
    uint32_t rif_at_admission = 0;
    uint64_t service_time_us = 0;
  };

  struct ProbeResp {
    uint32_t rif = 0;                // backend's current requests-in-flight
    uint64_t latency_us = 0;         // median recent latency near the current RIF
    bool latency_stale = false;     // retained estimate, or no estimate yet if latency is zero
  };

  struct HealthResp {
    bool healthy = true;
  };

  struct TelemetryResp {
    uint64_t completed = 0;
    uint64_t cpu_us = 0;
    uint64_t elapsed_us = 0;
    uint32_t rif = 0;
    uint32_t allocation_ppm = 0;
  };

  // True for the eight known message types.
  bool valid_type(uint8_t t);
  const char* to_string(MsgType t);

  // ---- big-endian primitives ----

  void put_u8(std::vector<uint8_t>& out, uint8_t v);
  void put_u32(std::vector<uint8_t>& out, uint32_t v);
  void put_u64(std::vector<uint8_t>& out, uint64_t v);
  // Callers guarantee `p` points at >= 4 / 8 readable bytes.
  uint32_t get_u32(const uint8_t* p);
  uint64_t get_u64(const uint8_t* p);

  // ---- header ----

  // Writes exactly kHeaderSize bytes to `out`.
  void encode_header(const FrameHeader& h, uint8_t out[kHeaderSize]);
  // Needs len >= kHeaderSize. False on unknown type or payload_len > kMaxPayload.
  bool decode_header(const uint8_t* buf, size_t len, FrameHeader& out);

  // ---- payload encode (fresh buffer) / append (onto an existing buffer) ----

  std::vector<uint8_t> encode_payload(const Query& m);
  std::vector<uint8_t> encode_payload(const QueryResp& m);
  std::vector<uint8_t> encode_payload(const ProbeResp& m);
  std::vector<uint8_t> encode_payload(const HealthResp& m);
  std::vector<uint8_t> encode_payload(const TelemetryResp& m);

  void append_payload(std::vector<uint8_t>& out, const Query& m);
  void append_payload(std::vector<uint8_t>& out, const QueryResp& m);
  void append_payload(std::vector<uint8_t>& out, const ProbeResp& m);
  void append_payload(std::vector<uint8_t>& out, const HealthResp& m);
  void append_payload(std::vector<uint8_t>& out, const TelemetryResp& m);

  // ---- payload decode: false if the size is wrong or a field is out of range ----

  bool decode_payload(const std::vector<uint8_t>& in, Query& out);
  bool decode_payload(const std::vector<uint8_t>& in, QueryResp& out);   // status must be 0..2
  bool decode_payload(const std::vector<uint8_t>& in, ProbeResp& out);
  bool decode_payload(const std::vector<uint8_t>& in, HealthResp& out);  // byte must be 0 or 1
  bool decode_payload(const std::vector<uint8_t>& in, TelemetryResp& out);

  // ---- whole frames ----

  // Header + payload as one contiguous buffer (one send() for small frames).
  std::vector<uint8_t> encode_frame(const Frame& f);
  void append_frame(std::vector<uint8_t>& out, const Frame& f);

  enum class ParseResult {
    OK,          // `out` filled, `consumed` = header + payload bytes
    NEED_MORE,   // incomplete frame; nothing consumed
    MALFORMED,   // bad type or oversized length; the stream is unusable
  };
  // Incremental parser for non-blocking readers (epoll/poll loops).
  ParseResult try_parse_frame(const uint8_t* buf, size_t len, Frame& out, size_t& consumed);

  // Frame builders, so call sites don't hand-assemble payloads.
  Frame make_query(uint64_t request_id, uint64_t cost);
  Frame make_query_resp(uint64_t request_id, Status status, uint64_t server_latency_us,
                        uint32_t rif = 0, uint64_t service = 0);
  Frame make_probe(uint64_t request_id);
  Frame make_probe_resp(uint64_t request_id, uint32_t rif, uint64_t latency_us,
                        bool latency_stale = false);
  Frame make_health(uint64_t request_id);
  Frame make_health_resp(uint64_t request_id, bool healthy);
  Frame make_telemetry(uint64_t request_id);
  Frame make_telemetry_resp(uint64_t request_id, const TelemetryResp& m);

  // ---- blocking I/O helpers ----

  // False on any send error (the connection should then be discarded).
  bool send_frame(transport::Connection& conn, const Frame& f);
  // Blocks until a full frame arrives. False on EOF, error, unknown type or
  // payload_len > kMaxPayload (the connection should then be discarded).
  bool recv_frame(transport::Connection& conn, Frame& out);

  // poll() for POLLIN. True if `fd` is readable, or has hit EOF/error (so the
  // next recv won't block); false on timeout or poll failure. timeout_ms < 0
  // waits forever. Retries on EINTR with the remaining time.
  bool wait_readable(int fd, int timeout_ms);

}
