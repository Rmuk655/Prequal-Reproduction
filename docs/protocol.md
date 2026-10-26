# Wire protocol

The contract between clients (load balancer, workload generator) and backend
replicas. The C++ reference is `common/include/wire.h` (namespace `wire`); a
backend only needs that header and `common` to speak it.

## Transport

- TCP (`common/include/transport.h`, `transport::make_tcp()`), `TCP_NODELAY` on.
- One connection carries a stream of frames in both directions.
- Clients **pipeline**: they may send many requests before reading any reply.
  The backend may answer in any order. Replies are matched by `request_id`.
- The client uses separate connections for queries and for probes, so a probe
  reply is never stuck behind a long query on the same socket. The backend
  should treat every connection the same way and serve all message types on all
  of them.

## Frame layout

Every message is a 13-byte header followed by `payload_len` payload bytes.
**All integers are big-endian (network byte order).**

| Offset | Size | Field         | Notes                                          |
| ------ | ---- | ------------- | ---------------------------------------------- |
| 0      | 1    | `type`        | `MsgType`, see below                           |
| 1      | 8    | `request_id`  | chosen by the requester, echoed in the reply   |
| 9      | 4    | `payload_len` | bytes that follow; must be `<= 1 MiB`          |
| 13     | n    | payload       | layout depends on `type`                       |

A receiver that sees an unknown `type` or `payload_len > 1 MiB` (`kMaxPayload`)
must treat the stream as corrupt and close the connection.

## Message types

| Value | Name          | Direction         | Payload size | Payload                                   |
| ----- | ------------- | ----------------- | ------------ | ----------------------------------------- |
| 1     | `QUERY`       | client -> backend | 8            | `uint64 cost`                             |
| 2     | `QUERY_RESP`  | backend -> client | 9            | `uint8 status`, `uint64 server_latency_us`|
| 3     | `PROBE`       | client -> backend | 0            | (empty)                                   |
| 4     | `PROBE_RESP`  | backend -> client | 12           | `uint32 rif`, `uint64 latency_us`         |
| 5     | `HEALTH`      | client -> backend | 0            | (empty)                                   |
| 6     | `HEALTH_RESP` | backend -> client | 1            | `uint8 healthy` (0 or 1)                  |

Payload sizes are exact: decoders reject a payload of any other length.

### QUERY (1)

- `cost`: abstract work units. The backend runs its CPU-bound hash loop for
  `cost` iterations (paper §5: iterations drawn from a normal distribution with
  sd = mean, truncated). The client draws it from `wg::CostDistribution`.

### QUERY_RESP (2)

- `status`: `0 = OK`, `1 = ERROR`, `2 = OVERLOADED` (backend shed the query).
  Any other value is malformed. The client counts `ERROR` and `OVERLOADED` as
  failures (they feed the client's health tracking and error counts).
- `server_latency_us`: time the backend spent on the query, from arrival to
  reply. This is informational only. The client measures end-to-end latency itself.

### PROBE (3) / PROBE_RESP (4)

Prequal's load signals (paper §4, "Load signals"):

- `rif`: the backend's requests in flight **right now**: queries received but
  not yet answered. Probes and health checks do not count.
- `latency_us`: the backend's estimate of query latency at its current load:
  the median of recent query latencies recorded at RIF values near the current
  RIF (the backend records `(latency, rif_at_arrival)` per query). If there is
  no data yet, report `0`.

Probe replies should be cheap and immediate, and must not wait behind queued
queries: the client times probes out after `probe_timeout_ms` (default 50 ms)
and then resets that probe connection.

### HEALTH (5) / HEALTH_RESP (6)

- `healthy`: `1` if the backend is willing to serve, `0` otherwise.

## Example bytes

`QUERY` with `request_id = 7`, `cost = 1000`:

```
01                         type = QUERY
00 00 00 00 00 00 00 07    request_id = 7
00 00 00 08                payload_len = 8
00 00 00 00 00 00 03 e8    cost = 1000
```

`PROBE_RESP` answering probe `request_id = 42`, `rif = 3`, `latency_us = 1500`:

```
04
00 00 00 00 00 00 00 2a
00 00 00 0c
00 00 00 03                rif = 3
00 00 00 00 00 00 05 dc    latency_us = 1500
```

## C++ helpers (`wire.h`)

| Need                                   | Function                                                |
| -------------------------------------- | ------------------------------------------------------- |
| Build a frame                          | `make_query`, `make_query_resp`, `make_probe`, `make_probe_resp`, `make_health`, `make_health_resp` |
| Blocking send / receive                | `send_frame(conn, f)`, `recv_frame(conn, f)`            |
| Non-blocking parse from a byte buffer  | `try_parse_frame(buf, len, f, consumed)` -> `OK / NEED_MORE / MALFORMED` |
| Serialize                              | `encode_frame`, `append_frame`, `encode_payload`, `append_payload` |
| Decode a payload                       | `decode_payload(frame.payload, msg)` (returns `false` if malformed) |
| Wait for data with a timeout           | `wait_readable(fd, timeout_ms)`                         |

Backend sketch:

```cpp
wire::Frame f;
while (wire::recv_frame(*conn, f)) {
  switch (f.type) {
    case wire::MsgType::QUERY: {
      wire::Query q;
      if (!wire::decode_payload(f.payload, q)) return;           // corrupt: drop conn
      uint64_t us = run_work(q.cost);
      wire::send_frame(*conn, wire::make_query_resp(f.request_id, wire::Status::OK, us));
      break;
    }
    case wire::MsgType::PROBE:
      wire::send_frame(*conn, wire::make_probe_resp(f.request_id, rif_now(), median_latency_us()));
      break;
    case wire::MsgType::HEALTH:
      wire::send_frame(*conn, wire::make_health_resp(f.request_id, true));
      break;
    default:
      return;                                                    // clients never send replies
  }
}
```

The sketch handles queries one at a time, which serializes a pipelined
connection. A real backend should run each query on a worker and write replies
under a per-connection lock, so that RIF reflects real concurrency.
