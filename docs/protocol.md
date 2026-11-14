# Wire protocol

The contract between clients (load balancer, workload generator) and backend replicas. C++ reference: `common/include/wire.h` (namespace `wire`).

## Transport and frames

- TCP with `TCP_NODELAY`. One connection carries frames in both directions. Clients pipeline requests; the backend may reply in any order; replies match by `request_id`.
- Clients use separate connections for queries and probes so a probe is never stuck behind a long query. The backend serves every message type on every connection.
- Frame = 13-byte header + `payload_len` bytes, **all integers big-endian**:

| Offset | Size | Field | Notes |
|---|---|---|---|
| 0 | 1 | `type` | `MsgType` |
| 1 | 8 | `request_id` | chosen by the requester, echoed in the reply |
| 9 | 4 | `payload_len` | must be `<= 1 MiB` (`kMaxPayload`) |
| 13 | n | payload | depends on `type` |

An unknown `type` or `payload_len > 1 MiB` means a corrupt stream: close the connection. Payload sizes are exact; decoders reject any other length.

## Message types

| Value | Name | Direction | Payload |
|---|---|---|---|
| 1 | `QUERY` | client -> backend | `uint64 cost` (8 B) |
| 2 | `QUERY_RESP` | backend -> client | `uint8 status`, `uint64 server_latency_us`, `uint32 rif_at_admission`, `uint64 service_time_us` (21 B) |
| 3 | `PROBE` | client -> backend | empty |
| 4 | `PROBE_RESP` | backend -> client | `uint32 rif`, `uint64 latency_us`, optional stale marker byte `1` (12 or 13 B) |
| 5 | `HEALTH` | client -> backend | empty |
| 6 | `HEALTH_RESP` | backend -> client | `uint8 healthy` (1 B) |
| 7 | `TELEMETRY` | client -> backend | empty |
| 8 | `TELEMETRY_RESP` | backend -> client | `uint64 completed`, `uint64 cpu_us`, `uint64 elapsed_us`, `uint32 rif`, `uint32 allocation_ppm` (32 B) |

- **QUERY `cost`**: CPU microseconds (not hash iterations or wall time). The backend runs a dependency-hash loop until `CLOCK_THREAD_CPUTIME_ID` reaches it; no machine calibration. Zero is valid.
- **QUERY_RESP**: `status` 0 = OK, 1 = ERROR, 2 = OVERLOADED (anything else is malformed); the client counts ERROR and OVERLOADED as failures. `server_latency_us` is queue admission to completed work (queueing and pacing sleeps included, network excluded) and is informational; the client measures end-to-end latency itself. `rif_at_admission` counts queued + executing queries right after admission, itself included. `service_time_us` is worker dequeue to completion, pacing sleeps included, queueing excluded. The 21-byte layout is not compatible with the old 9-byte one.
- **PROBE_RESP** (paper §4, "Load signals"): `rif` is admitted queries queued or executing right now (it drops when work completes, even if the client disconnected; probes, health and telemetry do not count). `latency_us` is the median latency of recent queries recorded at RIF values near the current RIF: at most 4096 samples within `--history-ms` (default 100 ms), taken from the nearest admission-RIF bucket (ties pooled, even median = integer midpoint); a recently idle backend can still report a nonzero value (target bucket RIF 1); with no recent samples it is 0. With `--retain-latency true` an empty window instead retains the last median and appends byte `1` to mark it stale (zero/unavailable before any completion; HCL and scored policies then fall back to RIF). Replies must be cheap and never wait behind queued queries: the client times probes out after `probe_timeout_ms` (default 50 ms) and resets the probe connection.
- **HEALTH_RESP**: `healthy` is 1 if the backend is willing to serve, else 0; any other value is malformed.
- **TELEMETRY_RESP**: `completed` cumulative completed work (disconnected clients included); `cpu_us` cumulative actual worker-thread CPU, accumulated after each slice (includes bookkeeping and response sending, excludes reader/main threads and sleeps); `elapsed_us` monotonic backend lifetime; `rif` as in a probe; `allocation_ppm` nominal allocation in millionths of a physical core (250000 = 0.25 CPU-seconds per wall second), not a utilization measure. Multi-field snapshots are approximate under concurrent completions.
- A nonempty PROBE/HEALTH/TELEMETRY payload, a malformed QUERY, or a reply sent to the server closes that connection's reader; already admitted work still completes.

Example, `QUERY` with `request_id = 7`, `cost = 1000`: `01 | 00 00 00 00 00 00 00 07 | 00 00 00 08 | 00 00 00 00 00 00 03 e8`.

## C++ helpers (`wire.h`)

Build frames with `make_query`, `make_query_resp`, `make_probe`, `make_probe_resp`, `make_health`, `make_health_resp`, `make_telemetry`, `make_telemetry_resp`; send/receive with `send_frame`/`recv_frame`; parse non-blocking with `try_parse_frame(buf, len, f, consumed)` (`OK / NEED_MORE / MALFORMED`); serialize with `encode_frame`/`append_frame`; decode with `decode_payload` (false if malformed); `wait_readable(fd, timeout_ms)` waits with a timeout.

## Real backend

```sh
build/backend/backend_server --host 127.0.0.1 --port 9000 --workers 1 \
  --allocation .25 --burst .5 --antagonist true \
  --antagonist-period-ms 1000 --seed 1 --metrics backend.csv
```

- Options: `--key value`, `--key=value`, `--config PATH` (CLI wins); `--help` lists them; invalid input exits nonzero with a diagnostic; `--port 0` picks an ephemeral port. After binding it prints `READY backend_server HOST:PORT`.
- Defaults: host `127.0.0.1`, port 9000, workers 1, allocation 1, burst = allocation, antagonist false, period 1000 ms, seed 1, history 100 ms. Require `0 < allocation <= burst <= workers`, allocation/workers >= 0.000001, workers 1..4096. Allocation and burst are physical CPU-seconds per wall second, not fractions of the worker count.
- Other options: `--work-multiplier` (integer 1..16, multiplies every query's `cost`), `--antagonist-pattern` (`exponential` default, `periodic`, `taper`, `ramp`, `poisson`), `--antagonist-multiplier` (0 = off, or >= 1; the inactive-phase capacity becomes `burst / multiplier` instead of `allocation`), `--antagonist-start-file PATH` (a file holding a shared start time, so several backends use one schedule origin), `--work-conserving` (default false; when true, all workers share one `CpuPacer` that reserves aggregate CPU time at the current capacity without banking idle time, so the backend as a whole, not each worker alone, stays at the configured rate).
- Structure: one process, a shared FIFO, `workers` work threads, one reader thread per connection. Admission increments RIF at once; probe, health and telemetry replies bypass the work queue. Replies are serialized per connection with a total 100 ms send deadline. The backend has no balancing policy; each client process owns its policy and private probe pool.

**Antagonist and CPU pacing.** The antagonist is a library, not an executable. Disabled, each worker has burst/workers CPU-seconds per wall second. Enabled, a seeded backend-local RNG picks the initial state with equal probability, then samples exponential active and inactive durations (`--antagonist-on-ms`, `--antagonist-off-ms`, both default to `--antagonist-period-ms`, integers in 1..86400000, history likewise). Active capacity is allocation/workers per worker, inactive is burst/workers. Workers run slices of at most 100 CPU µs (clock checked after each hash step) and then sleep for slice CPU time × (1/rate − 1): real CPU followed by real sleep, no idle credit. Achieved capacity is approximate (usually below the configured rate), and telemetry reports what was actually consumed. No affinity or cgroup quota is set; the external runner controls placement.

**Metrics and shutdown.** `--metrics PATH` writes CSV about every 250 ms plus a final row: `elapsed_us,completed,cpu_us,rif,allocation,available` (`available` is instantaneous capacity). SIGINT/SIGTERM stop accepting, interrupt readers and drain all admitted work before the final metrics. There is deliberately no admission limit or cancellation, so very large costs can take long to drain.
