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
| 2     | `QUERY_RESP`  | backend -> client | 21           | `uint8 status`, `uint64 server_latency_us`, `uint32 rif_at_admission`, `uint64 service_time_us` |
| 3     | `PROBE`       | client -> backend | 0            | (empty)                                   |
| 4     | `PROBE_RESP`  | backend -> client | 12 or 13     | `uint32 rif`, `uint64 latency_us`, optional stale marker `1` |
| 5     | `HEALTH`      | client -> backend | 0            | (empty)                                   |
| 6     | `HEALTH_RESP` | backend -> client | 1            | `uint8 healthy` (0 or 1)                  |
| 7     | `TELEMETRY`   | client -> backend | 0            | (empty)                                   |
| 8     | `TELEMETRY_RESP` | backend -> client | 32         | `uint64 completed`, `uint64 cpu_us`, `uint64 elapsed_us`, `uint32 rif`, `uint32 allocation_ppm` |

Payload sizes are exact: decoders reject a payload of any other length.

### QUERY (1)

- `cost`: **CPU microseconds**, not hash iterations or wall time. The backend
  runs a real dependency-hash computation until `CLOCK_THREAD_CPUTIME_ID`
  measures the requested CPU duration. No machine-specific calibration is used.
  Zero is valid. Clients must choose their cost distribution in these units.

### QUERY_RESP (2)

- `status`: `0 = OK`, `1 = ERROR`, `2 = OVERLOADED` (backend shed the query).
  Any other value is malformed. The client counts `ERROR` and `OVERLOADED` as
  failures (they feed the client's health tracking and error counts).
- `server_latency_us`: monotonic time from queue admission to completed work,
  including queueing and pacing sleeps, excluding network and response sending.
  This is informational only; the client measures end-to-end latency itself.
- `rif_at_admission`: queued + executing queries immediately after this query
  was admitted (including itself).
- `service_time_us`: monotonic time from worker dequeue to completed work,
  including pacing sleeps but excluding queueing and network.

The extended response is deliberately a strict 21-byte payload, not compatible
with old 9-byte binaries. Rebuild both ends. The C++ three-argument
`make_query_resp(id, status, latency)` remains source-compatible: the new fields
default to zero.

### PROBE (3) / PROBE_RESP (4)

Prequal's load signals (paper §4, "Load signals"):

- `rif`: the backend's requests in flight **right now**: admitted queries that
  are queued or executing. It decreases on completed work, before sending the
  reply, even if the client disconnected or timed out. Probes, health checks,
  and telemetry do not count.
- `latency_us`: the backend's estimate of query latency at its current load:
  the median of recent query latencies recorded at RIF values near the current
  RIF (the backend records `(latency, rif_at_admission)` per completed query).
  The backend retains at most 4096 samples completed within `--history-ms`
  (default **100 ms**), chooses the nearest available admission-RIF bucket, and
  returns its median. Equidistant buckets are pooled; an even-sized median is
  the integer midpoint. At idle the target bucket is RIF 1, so a recently idle
  backend can still report a nonzero estimate. Without recent samples it is `0`.
  This is the historical default. With `--retain-latency true`, an empty window
  instead retains the last reported median (or the last completed query latency
  if no median has been reported). Such replies append byte `1`, explicitly
  marking the estimate stale. Before any completion, the marked estimate is
  zero/unavailable; HCL uses RIF among cold candidates if any lacks an estimate,
  rather than ranking unavailable latency as fastest. Scored pool policies also
  fall back to RIF while a candidate has a marked unavailable estimate.
  Fresh and historical replies remain 12 bytes; the only valid 13th byte is `1`.

Probe replies should be cheap and immediate, and must not wait behind queued
queries: the client times probes out after `probe_timeout_ms` (default 50 ms)
and then resets that probe connection.

### HEALTH (5) / HEALTH_RESP (6)

- `healthy`: `1` if the backend is willing to serve, `0` otherwise.

### TELEMETRY (7) / TELEMETRY_RESP (8)

- `completed`: cumulative completed work, including disconnected clients.
- `cpu_us`: cumulative **actual worker-thread CPU microseconds**, accumulated
  after each CPU slice, not credited only at request completion. Includes worker
  bookkeeping and response sending; excludes reader/main-thread CPU and sleeps.
- `elapsed_us`: monotonic backend lifetime in microseconds.
- `rif`: the same instantaneous signal as a probe.
- `allocation_ppm`: nominal configured allocation in millionths of a physical
  core (`250000` means `.25` CPU-seconds per wall second). This is not a
  utilization measurement or the antagonist's instantaneous available capacity.
  Multi-field snapshots are approximate under concurrent completions.

Requests with a nonempty PROBE, HEALTH, or TELEMETRY payload, malformed QUERY
payloads, and replies sent to the server close that connection's reader.
Already admitted work is still completed.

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
| Build a frame                          | `make_query`, `make_query_resp`, `make_probe`, `make_probe_resp`, `make_health`, `make_health_resp`, `make_telemetry`, `make_telemetry_resp` |
| Blocking send / receive                | `send_frame(conn, f)`, `recv_frame(conn, f)`            |
| Non-blocking parse from a byte buffer  | `try_parse_frame(buf, len, f, consumed)` -> `OK / NEED_MORE / MALFORMED` |
| Serialize                              | `encode_frame`, `append_frame`, `encode_payload`, `append_payload` |
| Decode a payload                       | `decode_payload(frame.payload, msg)` (returns `false` if malformed) |
| Wait for data with a timeout           | `wait_readable(fd, timeout_ms)`                         |

## Real backend

```sh
build/backend/backend_server --host 127.0.0.1 --port 9000 --workers 1 \
  --allocation .25 --burst .5 --antagonist true \
  --antagonist-period-ms 1000 --seed 1 --metrics backend.csv
```

`config::Config` accepts `--key value`, `--key=value`, and `--config PATH`
with `key=value` file entries; CLI values win. Unknown options, invalid values,
bind errors, and metrics-file errors exit nonzero with a stderr diagnostic.
`--help` describes the CLI. `--port 0` asks the kernel for an ephemeral port.
After binding and initializing, stdout prints `READY backend_server HOST:PORT`
with the actual bound endpoint, flushed immediately.

Defaults: host `127.0.0.1`, port `9000`, workers `1`, allocation `1`, burst
equal to allocation, antagonist `false`, period `1000` ms, seed `1`, history
`100` ms. Metrics are disabled unless `--metrics PATH` is supplied.
Require `0 < allocation <= burst <= workers` and allocation/workers at least
`0.000001`; workers must be 1..4096. Allocation and burst are physical
CPU-seconds per wall second, **not normalized fractions of the worker count**.

Each backend is an independent process with a shared FIFO and `workers` work
threads. Each connection has a reader thread: admission immediately increments
RIF, while probe/health/telemetry replies bypass the work queue. Pipelined
requests and overlapping IDs on different connections are independent. Replies
are serialized under a per-connection mutex with a total 100 ms send deadline;
a failed/slow connection cannot permanently wedge a worker. Finished readers
are joined and reaped continuously; queued jobs retain only their own socket.
The backend contains no load-balancing policy or shared client probe pool;
each client process continues to own its policy and private asynchronous pool.

### Embedded antagonist and real CPU pacing

The antagonist is a library, not an executable or a synthetic CPU counter.
With it disabled (always inactive), each worker has burst/workers CPU-seconds per wall
second. When enabled, a backend-local seeded RNG chooses the initial active
state with equal probability, then independently samples **exponential** active
and inactive durations. Active capacity is allocation/workers per worker;
inactive capacity is burst/workers. `--antagonist-on-ms` and
`--antagonist-off-ms` set the two mean episode durations independently; both
default to `--antagonist-period-ms`. These means and history must be integer
milliseconds in 1..86400000. A period is a mean episode duration, not a
deterministic full on/off cycle. Seeds and time origin are local to each backend;
use different seeds for independent backend schedules. There are no
policy-dependent parameters.

Workers sample the current remaining rate at every slice. Each slice targets
at most **100 CPU microseconds**, checking the thread CPU clock after each
dependency-hash step (a clock-check-sized overshoot is possible). It then sleeps
for measured slice CPU time times `(1/rate - 1)`. This consumes real CPU followed
by real sleep, without idle-credit accumulation or invented utilization.
The episode schedule advances by elapsed monotonic time even when idle.
Bookkeeping, clock checks, OS scheduling, and sleep granularity mean achieved
capacity is approximate (usually below the configured rate); the telemetry
reports what the worker threads actually consumed. No affinity or cgroup quota
is imposed; the external runner controls placement and host contention.

### Metrics and shutdown

`--metrics PATH` writes/flushed CSV approximately every 250 ms, plus a final
row after draining:

```
elapsed_us,completed,cpu_us,rif,allocation,available
```

The first four columns use telemetry's cumulative units. `allocation` is the
nominal configured physical-core allocation; `available` is instantaneous total
capacity (allocation when active, burst when inactive/disabled).

SIGINT/SIGTERM stop accepting, interrupt connection readers, and drain all
admitted work before joining threads and writing final metrics. Half-closed or
disconnected clients do not cancel jobs. There is deliberately no admission
limit or work cancellation in this first backend: queue memory and drain time
grow with offered load/accepted CPU cost. Extremely large costs can therefore
take a long time to drain. Readers and non-worker CPU are not capacity-limited.
