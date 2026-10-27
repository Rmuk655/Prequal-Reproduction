// Wire protocol: byte layout, encode/decode round trips, the incremental
// parser, and the blocking helpers over a real loopback TCP connection.
#include <cstdint>
#include <cstring>
#include <memory>
#include <string>
#include <thread>
#include <vector>

#include <netinet/in.h>
#include <sys/socket.h>

#include "test_harness.h"
#include "transport.h"
#include "wire.h"

namespace {

  // Connected client/server pair on 127.0.0.1 with a kernel-chosen port.
  // connect() completes against the listen backlog, so no thread is needed.
  struct LoopbackPair {
    std::unique_ptr<transport::Transport> tp = transport::make_tcp();
    std::unique_ptr<transport::Listener> listener;
    std::unique_ptr<transport::Connection> client;
    std::unique_ptr<transport::Connection> server;

    bool open() {
      listener = tp->listen({"127.0.0.1", "0"});
      if (!listener) return false;
      sockaddr_in addr;
      socklen_t len = sizeof(addr);
      if (::getsockname(listener->fd(), reinterpret_cast<sockaddr*>(&addr), &len) != 0) return false;
      std::string port = std::to_string(ntohs(addr.sin_port));
      client = tp->connect({"127.0.0.1", port});
      if (!client) return false;
      server = listener->accept();
      return server != nullptr;
    }
  };

  std::vector<uint8_t> header_bytes(const wire::FrameHeader& h) {
    uint8_t raw[wire::kHeaderSize];
    wire::encode_header(h, raw);
    return std::vector<uint8_t>(raw, raw + wire::kHeaderSize);
  }

}

TEST(big_endian_primitives) {
  std::vector<uint8_t> out;
  wire::put_u8(out, 0xAB);
  wire::put_u32(out, 0x01020304u);
  wire::put_u64(out, 0x1122334455667788ull);
  REQUIRE(out.size() == 13u);
  const uint8_t expect[] = {0xAB, 0x01, 0x02, 0x03, 0x04,
                            0x11, 0x22, 0x33, 0x44, 0x55, 0x66, 0x77, 0x88};
  CHECK(std::memcmp(out.data(), expect, sizeof(expect)) == 0);
  CHECK_EQ(wire::get_u32(out.data() + 1), 0x01020304u);
  CHECK_EQ(wire::get_u64(out.data() + 5), 0x1122334455667788ull);
}

TEST(valid_type_and_names) {
  CHECK(!wire::valid_type(0));
  for (uint8_t t = 1; t <= 8; ++t) CHECK(wire::valid_type(t));
  CHECK(!wire::valid_type(9));
  CHECK(!wire::valid_type(255));
  CHECK(wire::to_string(wire::MsgType::PROBE) != nullptr);
  CHECK(std::strlen(wire::to_string(wire::MsgType::QUERY_RESP)) > 0);
}

TEST(header_layout_and_round_trip) {
  wire::FrameHeader h;
  h.type = wire::MsgType::PROBE_RESP;
  h.request_id = 0x0102030405060708ull;
  h.payload_len = 12;
  std::vector<uint8_t> raw = header_bytes(h);
  CHECK_EQ(raw[0], 4);
  CHECK_EQ(raw[1], 0x01);
  CHECK_EQ(raw[8], 0x08);
  CHECK_EQ(raw[9], 0);
  CHECK_EQ(raw[12], 12);

  wire::FrameHeader d;
  REQUIRE(wire::decode_header(raw.data(), raw.size(), d));
  CHECK(d.type == wire::MsgType::PROBE_RESP);
  CHECK_EQ(d.request_id, h.request_id);
  CHECK_EQ(d.payload_len, 12u);
}

TEST(header_rejects_bad_type_and_oversize) {
  wire::FrameHeader h;
  h.type = wire::MsgType::QUERY;
  h.payload_len = 8;
  std::vector<uint8_t> raw = header_bytes(h);
  wire::FrameHeader d;

  raw[0] = 0;
  CHECK(!wire::decode_header(raw.data(), raw.size(), d));
  raw[0] = 9;
  CHECK(!wire::decode_header(raw.data(), raw.size(), d));

  h.payload_len = wire::kMaxPayload;
  raw = header_bytes(h);
  CHECK(wire::decode_header(raw.data(), raw.size(), d));
  h.payload_len = wire::kMaxPayload + 1;
  raw = header_bytes(h);
  CHECK(!wire::decode_header(raw.data(), raw.size(), d));
}

TEST(query_payload_round_trip) {
  wire::Query q;
  q.cost = 0xDEADBEEFCAFEull;
  std::vector<uint8_t> p = wire::encode_payload(q);
  CHECK_EQ(p.size(), wire::kQuerySize);
  wire::Query d;
  REQUIRE(wire::decode_payload(p, d));
  CHECK_EQ(d.cost, q.cost);

  std::vector<uint8_t> appended = {9, 9};
  wire::append_payload(appended, q);
  CHECK_EQ(appended.size(), 2 + wire::kQuerySize);
  CHECK(std::vector<uint8_t>(appended.begin() + 2, appended.end()) == p);

  p.push_back(0);
  CHECK(!wire::decode_payload(p, d));
  CHECK(!wire::decode_payload(std::vector<uint8_t>(7, 0), d));
}

TEST(query_resp_payload_round_trip) {
  for (wire::Status st : {wire::Status::OK, wire::Status::ERROR, wire::Status::OVERLOADED}) {
    wire::QueryResp r;
    r.status = st;
    r.server_latency_us = 123456789ull;
    std::vector<uint8_t> p = wire::encode_payload(r);
    CHECK_EQ(p.size(), wire::kQueryRespSize);
    CHECK_EQ(p[0], static_cast<uint8_t>(st));
    wire::QueryResp d;
    REQUIRE(wire::decode_payload(p, d));
    CHECK(d.status == st);
    CHECK_EQ(d.server_latency_us, 123456789ull);
  }
  wire::QueryResp r;
  std::vector<uint8_t> p = wire::encode_payload(r);
  p[0] = 3;   // not a Status
  wire::QueryResp d;
  CHECK(!wire::decode_payload(p, d));
  CHECK(!wire::decode_payload(std::vector<uint8_t>(8, 0), d));
}

TEST(probe_resp_payload_round_trip) {
  wire::ProbeResp r;
  r.rif = 0xFFFFFFFFu;
  r.latency_us = 42;
  std::vector<uint8_t> p = wire::encode_payload(r);
  CHECK_EQ(p.size(), wire::kProbeRespSize);
  CHECK_EQ(p[0], 0xFF);
  wire::ProbeResp d;
  REQUIRE(wire::decode_payload(p, d));
  CHECK_EQ(d.rif, 0xFFFFFFFFu);
  CHECK_EQ(d.latency_us, 42u);
  CHECK(!wire::decode_payload(std::vector<uint8_t>(11, 0), d));
  CHECK(!wire::decode_payload(std::vector<uint8_t>(), d));
}

TEST(health_resp_payload_round_trip) {
  for (bool healthy : {true, false}) {
    wire::HealthResp r;
    r.healthy = healthy;
    std::vector<uint8_t> p = wire::encode_payload(r);
    CHECK_EQ(p.size(), wire::kHealthRespSize);
    CHECK_EQ(p[0], healthy ? 1 : 0);
    wire::HealthResp d;
    d.healthy = !healthy;
    REQUIRE(wire::decode_payload(p, d));
    CHECK_EQ(d.healthy, healthy);
  }
  wire::HealthResp d;
  CHECK(!wire::decode_payload(std::vector<uint8_t>{2}, d));
  CHECK(!wire::decode_payload(std::vector<uint8_t>{1, 0}, d));
}

TEST(builders_set_type_id_and_payload) {
  wire::Frame f = wire::make_query(7, 5000);
  CHECK(f.type == wire::MsgType::QUERY);
  CHECK_EQ(f.request_id, 7u);
  wire::Query q;
  REQUIRE(wire::decode_payload(f.payload, q));
  CHECK_EQ(q.cost, 5000u);

  f = wire::make_query_resp(8, wire::Status::OVERLOADED, 99);
  CHECK(f.type == wire::MsgType::QUERY_RESP);
  CHECK_EQ(f.request_id, 8u);
  wire::QueryResp qr;
  REQUIRE(wire::decode_payload(f.payload, qr));
  CHECK(qr.status == wire::Status::OVERLOADED);
  CHECK_EQ(qr.server_latency_us, 99u);

  f = wire::make_probe(9);
  CHECK(f.type == wire::MsgType::PROBE);
  CHECK_EQ(f.request_id, 9u);
  CHECK(f.payload.empty());

  f = wire::make_probe_resp(10, 3, 1500);
  CHECK(f.type == wire::MsgType::PROBE_RESP);
  wire::ProbeResp pr;
  REQUIRE(wire::decode_payload(f.payload, pr));
  CHECK_EQ(pr.rif, 3u);
  CHECK_EQ(pr.latency_us, 1500u);

  f = wire::make_health(11);
  CHECK(f.type == wire::MsgType::HEALTH);
  CHECK(f.payload.empty());

  f = wire::make_health_resp(12, false);
  CHECK(f.type == wire::MsgType::HEALTH_RESP);
  wire::HealthResp hr;
  REQUIRE(wire::decode_payload(f.payload, hr));
  CHECK(!hr.healthy);
}

TEST(encode_frame_layout) {
  wire::Frame f = wire::make_query(0x42, 1000);
  std::vector<uint8_t> buf = wire::encode_frame(f);
  REQUIRE(buf.size() == wire::kHeaderSize + wire::kQuerySize);
  CHECK_EQ(buf[0], 1);
  CHECK_EQ(wire::get_u64(buf.data() + 1), 0x42u);
  CHECK_EQ(wire::get_u32(buf.data() + 9), static_cast<uint32_t>(wire::kQuerySize));
  CHECK_EQ(wire::get_u64(buf.data() + 13), 1000u);

  std::vector<uint8_t> appended = {0xEE};
  wire::append_frame(appended, f);
  CHECK_EQ(appended.size(), 1 + buf.size());
  CHECK(std::vector<uint8_t>(appended.begin() + 1, appended.end()) == buf);
}

TEST(try_parse_frame_incremental) {
  std::vector<uint8_t> buf;
  wire::append_frame(buf, wire::make_query(1, 11));
  wire::append_frame(buf, wire::make_probe(2));
  wire::append_frame(buf, wire::make_probe_resp(3, 4, 5));
  size_t first_len = wire::kHeaderSize + wire::kQuerySize;

  // Every strict prefix of the first frame is incomplete and consumes nothing.
  for (size_t n = 0; n < first_len; ++n) {
    wire::Frame f;
    size_t consumed = 777;
    CHECK(wire::try_parse_frame(buf.data(), n, f, consumed) == wire::ParseResult::NEED_MORE);
  }

  size_t used = 0;
  std::vector<wire::Frame> got;
  while (true) {
    wire::Frame f;
    size_t consumed = 0;
    wire::ParseResult r = wire::try_parse_frame(buf.data() + used, buf.size() - used, f, consumed);
    if (r != wire::ParseResult::OK) {
      CHECK(r == wire::ParseResult::NEED_MORE);
      break;
    }
    CHECK(consumed > 0);
    used += consumed;
    got.push_back(f);
  }
  CHECK_EQ(used, buf.size());
  REQUIRE(got.size() == 3u);
  CHECK(got[0].type == wire::MsgType::QUERY);
  CHECK_EQ(got[0].request_id, 1u);
  CHECK(got[1].type == wire::MsgType::PROBE);
  CHECK(got[1].payload.empty());
  CHECK(got[2].type == wire::MsgType::PROBE_RESP);
  wire::ProbeResp pr;
  REQUIRE(wire::decode_payload(got[2].payload, pr));
  CHECK_EQ(pr.rif, 4u);
  CHECK_EQ(pr.latency_us, 5u);
}

TEST(try_parse_frame_malformed) {
  std::vector<uint8_t> buf = wire::encode_frame(wire::make_probe(1));
  buf[0] = 0x99;
  wire::Frame f;
  size_t consumed = 0;
  CHECK(wire::try_parse_frame(buf.data(), buf.size(), f, consumed) == wire::ParseResult::MALFORMED);

  wire::FrameHeader h;
  h.type = wire::MsgType::QUERY;
  h.payload_len = wire::kMaxPayload + 1;
  buf = header_bytes(h);
  CHECK(wire::try_parse_frame(buf.data(), buf.size(), f, consumed) == wire::ParseResult::MALFORMED);
}

TEST(send_recv_over_loopback) {
  LoopbackPair lp;
  REQUIRE(lp.open());

  // Pipeline several frames before reading any.
  CHECK(wire::send_frame(*lp.client, wire::make_query(1, 100)));
  CHECK(wire::send_frame(*lp.client, wire::make_probe(2)));
  CHECK(wire::send_frame(*lp.client, wire::make_health(3)));

  wire::Frame f;
  REQUIRE(wire::recv_frame(*lp.server, f));
  CHECK(f.type == wire::MsgType::QUERY);
  CHECK_EQ(f.request_id, 1u);
  wire::Query q;
  CHECK(wire::decode_payload(f.payload, q));
  CHECK_EQ(q.cost, 100u);
  REQUIRE(wire::recv_frame(*lp.server, f));
  CHECK(f.type == wire::MsgType::PROBE);
  CHECK_EQ(f.request_id, 2u);
  REQUIRE(wire::recv_frame(*lp.server, f));
  CHECK(f.type == wire::MsgType::HEALTH);
  CHECK_EQ(f.request_id, 3u);

  // And the other direction.
  CHECK(wire::send_frame(*lp.server, wire::make_probe_resp(2, 17, 900)));
  REQUIRE(wire::recv_frame(*lp.client, f));
  CHECK(f.type == wire::MsgType::PROBE_RESP);
  wire::ProbeResp pr;
  CHECK(wire::decode_payload(f.payload, pr));
  CHECK_EQ(pr.rif, 17u);
  CHECK_EQ(pr.latency_us, 900u);
}

TEST(recv_frame_large_payload) {
  LoopbackPair lp;
  REQUIRE(lp.open());
  // A frame bigger than a socket buffer must still arrive intact; send from a
  // thread so the reader drains concurrently.
  wire::Frame big;
  big.type = wire::MsgType::QUERY_RESP;   // payload content isn't validated by recv_frame
  big.request_id = 5;
  big.payload.resize(512 * 1024);
  for (size_t i = 0; i < big.payload.size(); ++i) big.payload[i] = static_cast<uint8_t>(i * 7);
  bool sent = false;
  std::thread t([&] { sent = wire::send_frame(*lp.client, big); });
  wire::Frame f;
  bool got = wire::recv_frame(*lp.server, f);
  t.join();
  CHECK(sent);
  REQUIRE(got);
  CHECK_EQ(f.request_id, 5u);
  CHECK(f.payload == big.payload);
}

TEST(recv_frame_fails_on_eof_and_garbage) {
  {
    LoopbackPair lp;
    REQUIRE(lp.open());
    lp.client->close();
    wire::Frame f;
    CHECK(!wire::recv_frame(*lp.server, f));
  }
  {
    LoopbackPair lp;
    REQUIRE(lp.open());
    // Half a header, then EOF.
    uint8_t partial[5] = {1, 0, 0, 0, 0};
    CHECK(lp.client->send_all(partial, sizeof(partial)));
    lp.client->close();
    wire::Frame f;
    CHECK(!wire::recv_frame(*lp.server, f));
  }
  {
    LoopbackPair lp;
    REQUIRE(lp.open());
    std::vector<uint8_t> raw = wire::encode_frame(wire::make_probe(1));
    raw[0] = 42;   // unknown type
    CHECK(lp.client->send_all(raw.data(), raw.size()));
    wire::Frame f;
    CHECK(!wire::recv_frame(*lp.server, f));
  }
  {
    LoopbackPair lp;
    REQUIRE(lp.open());
    wire::FrameHeader h;
    h.type = wire::MsgType::QUERY;
    h.payload_len = wire::kMaxPayload + 1;
    std::vector<uint8_t> raw = header_bytes(h);
    CHECK(lp.client->send_all(raw.data(), raw.size()));
    wire::Frame f;
    CHECK(!wire::recv_frame(*lp.server, f));
  }
}

TEST(wait_readable_semantics) {
  LoopbackPair lp;
  REQUIRE(lp.open());
  int fd = lp.server->fd();

  CHECK(!wire::wait_readable(fd, 0));
  CHECK(!wire::wait_readable(fd, 20));

  CHECK(wire::send_frame(*lp.client, wire::make_probe(1)));
  CHECK(wire::wait_readable(fd, 1000));
  wire::Frame f;
  CHECK(wire::recv_frame(*lp.server, f));
  CHECK(!wire::wait_readable(fd, 0));

  // EOF counts as readable so the caller's next recv doesn't block.
  lp.client->close();
  CHECK(wire::wait_readable(fd, 1000));
}
