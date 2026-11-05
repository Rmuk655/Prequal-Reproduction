# System design

Design of the Prequal reproduction: block diagram, pseudocode and flow charts for the probe pool, HCL (hot-cold lexicographic) selection and asynchronous probing. Source: `load_balancer/src/probe_pool.cpp`, `candidate_selection.cpp`, `probe_manager.cpp`, `router.cpp`. Parameter defaults are in `load_balancer/include/probe_pool.h` and `probe_manager.h`.

## 1. Block diagram

```mermaid
flowchart LR
  subgraph Client["Client process (workload generator)"]
    ARR[Arrival generator] --> R[Router: route / on_send / on_complete]
    R --> POL[Selection policy<br/>Prequal, WRR, LL, LL-Po2C, YARP-Po2C, Linear, C3, random, RR]
    POL --> POOL[(Probe pool<br/>max 16 probes)]
    R -->|on_query| PM[ProbeManager<br/>background worker threads]
    PM -->|fold replies| POOL
    R --> CNT[Client-local outstanding counts]
  end
  subgraph Backends["Backend servers 1..N"]
    S1[RPC reception] --> W[Work threads<br/>duty-cycled CPU]
    S1 --> PH[Probe handler thread]
    PH --> T[RIF + latency tracker<br/>RIF++ on admit, RIF-- on completion]
    W --> T
    A[Antagonist thread<br/>varies available CPU]
    A --> W
  end
  R -->|WORK RPC to the chosen server| S1
  PM -->|PROBE RPC to sampled servers| PH
  PH -->|RIF + estimated latency| PM
  MET[Metrics: client CSVs, backend samples, pcap] -.-> Client
  MET -.-> Backends
```

Work requests go only to the server chosen by the policy. Probes travel on separate persistent connections and never block the query path.

## 2. Asynchronous probing

`ProbeManager` keeps all probe network I/O off the query path.

- Rate: `r_probe` probes per query on average (default 3). A fractional accumulator sends floor or ceil of `r_probe` per query.
- Targets: chosen uniformly at random without replacement for each query.
- Idle probing: if no query arrived for `idle_probe_interval` (100 ms), probe one random server, and repeat every interval while idle, so the pool is not stale when traffic resumes.
- Timeout: a probe with no reply within `probe_timeout` (50 ms) counts as failed. Only that probe is dropped; the connection stays open and the late reply is ignored.
- Connections: one persistent connection per server, opened lazily and retried with backoff (10 ms to 1 s).

```text
on_query():                       // called once per query, returns immediately
    acc += r_probe
    k = floor(acc); acc -= k
    for server in sample_without_replacement(servers, k):
        enqueue probe(server) to its worker thread; ring doorbell

worker loop (per thread, owns a subset of servers):
    poll(connections, doorbell, next_deadline)
    for each queued probe: send PROBE_REQ on the server's connection
    for each PROBE_RESP (rif, latency): pool.add({server, rif, latency, now})
    for each probe past its deadline: count it failed, keep the connection
    on EOF / I/O error / bad frame: close connection, retry after backoff
    if worker 0 and now - max(last_query, last_idle) >= idle_probe_interval:
        probe one random server; last_idle = now
```

```mermaid
flowchart TD
  Q[Query arrives] --> OQ[on_query: add r_probe to accumulator]
  OQ --> K[k = floor of accumulator]
  K --> SM[Sample k servers without replacement]
  SM --> ENQ[Queue probes to worker threads]
  ENQ --> SEND[Worker sends PROBE_REQ]
  SEND --> RESP{Reply within probe_timeout?}
  RESP -->|yes| ADD[pool.add server, RIF, latency, time]
  RESP -->|no| FAIL[Count probe failed, keep connection]
  IDLE[No query for idle interval] --> ONE[Probe one random server] --> SEND
```

## 3. Probe pool

The pool holds at most `m = 16` recent probe responses and answers "which server gets the next query?" without any network call.

A probe leaves the pool when:
1. a full pool evicts the oldest probe on `add()`;
2. its age exceeds `max_age` (1 s);
3. it has been used `b_reuse` times, where `b_reuse = max(1, (1 + delta) / ((1 - m/n) * r_probe - r_remove))`, and unlimited if the denominator is not positive (common with few servers). A fractional budget is randomly rounded per probe;
4. `remove_per_query` drops `r_remove` probes per query on average, alternating between the oldest probe and the HCL-worst probe.

After each send, the RIF of every cached probe for the chosen server is incremented by 1 (latency unchanged), so older duplicates cannot attract the next query too.

```text
add(p):
    if pool.size == m: evict oldest
    p.budget = random_round(b_reuse)        // infinity if denominator <= 0
    pool.append(p)

remove_per_query(now):                      // r_remove times per query on average
    drop probes older than max_age
    if turn is even: drop oldest probe
    else:            drop HCL-worst probe   // hot: highest RIF; none hot: highest latency
    flip turn

on_send(server):
    best = best usable probe for server
    best.uses += 1; if best.uses >= best.budget: remove best
    for every probe q of server: q.rif += 1
```

## 4. HCL selection

The hot/cold threshold is the `q_rif` quantile (default 0.84) of the RIF values in the raw response history (last 4096 responses, at most 1 s old), not of the pool entries. This avoids biasing the load distribution through eviction and reuse.

```text
select(now, eligible):
    drop probes older than max_age
    C = probes passing eligible()
    if |C| < min_select_size (2): return none       // caller picks a random server
    T = quantile(q_rif, rif of raw response history)
    cold = { p in C : p.rif <= T }                  // if q_rif >= 1 nothing is hot
    if cold is not empty:
        return argmin over cold of (p.latency, then p.rif, then newest)
    else:                                           // all servers hot
        return argmin over C of (p.rif, then p.latency, then newest)
```

```mermaid
flowchart TD
  S[select called] --> E[Drop expired probes, apply health filter]
  E --> N{At least 2 usable probes?}
  N -->|no| RND[Return none: caller picks a random server]
  N -->|yes| TH[Threshold T = q_rif quantile of recent RIF history]
  TH --> CO{Any probe with RIF at most T?}
  CO -->|yes| COLD[Choose lowest latency among cold probes]
  CO -->|no| HOT[Choose lowest RIF among all probes]
  COLD --> OUT[Chosen server]
  HOT --> OUT
  OUT --> SEND[on_send: RIF plus 1 for that server, use count plus 1]
  SEND --> RM[remove_per_query]
```

## 5. End-to-end request path

1. The client calls `route()`. The router asks the pool for a server; the policy falls back to a random server when no pick is possible.
2. The client sends the WORK RPC and calls `on_send()`.
3. `on_query()` hands `r_probe` probes to the background workers. Query latency never waits on them.
4. The backend admits the request (RIF++), executes it on duty-cycled CPU (the antagonist varies available CPU), and replies (RIF--). Probe replies carry current RIF and the median latency at that RIF.
5. The client calls `on_complete()`; metrics are written to CSV for analysis.

## References

1. B. Wydrowski, R. Kleinberg, S. M. Rumble, A. Archer, "Load is not what you should balance: Introducing Prequal", NSDI 2024. Local copy: `docs/paper/nsdi24-wydrowski.pdf`.
2. M. Mitzenmacher, "The Power of Two Choices in Randomized Load Balancing", IEEE Transactions on Parallel and Distributed Systems, 2001.
3. L. Suresh, M. Canini, S. Schmid, A. Feldmann, "C3: Cutting Tail Latency in Cloud Data Stores via Adaptive Replica Selection", NSDI 2015.
