# System design

Design of the Prequal reproduction: block diagram, pseudocode and flow charts for the probe pool, HCL (hot-cold lexicographic) selection and asynchronous probing. Source: `load_balancer/src/probe_pool.cpp`, `candidate_selection.cpp`, `probe_manager.cpp`, `router.cpp`. Parameter defaults are in `load_balancer/include/probe_pool.h` and `probe_manager.h`.

## 1. Block diagram

![diagram](../figures/design/block.png)

Source: `docs/diagrams/block.dot` (Graphviz; regenerate with `dot -Tpng -Gdpi=150`).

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

![diagram](../figures/design/probing.png)

Source: `docs/diagrams/probing.dot` (Graphviz; regenerate with `dot -Tpng -Gdpi=150`).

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
    cold = { p in C : p.rif <= T }                  // hot means rif > T (strict); q_rif >= 1: nothing is hot; q_rif <= 0: all hot
    // special case: if every probe has a stale, zero latency, rank by RIF only (threshold 0)
    if cold is not empty:
        return argmin over cold of (p.latency, then p.rif, then newest)
    else:                                           // all servers hot
        return argmin over C of (p.rif, then p.latency, then newest)
```

![diagram](../figures/design/hcl.png)

Source: `docs/diagrams/hcl.dot` (Graphviz; regenerate with `dot -Tpng -Gdpi=150`).

## 5. End-to-end request path

1. The client calls `route()`. The router asks the pool for a server; the policy falls back to a random server when no pick is possible.
2. The client sends the WORK RPC and calls `on_send()`.
3. `on_query()` hands `r_probe` probes to the background workers. Query latency never waits on them.
4. The backend admits the request (RIF++), executes it on duty-cycled CPU (the antagonist varies available CPU), and replies (RIF--). Probe replies carry current RIF and the median latency at that RIF.
5. The client calls `on_complete()`; metrics are written to CSV for analysis.

## References

1. B. Wydrowski, R. Kleinberg, S. M. Rumble, A. Archer, "Load is not what you should balance: Introducing Prequal", NSDI 2024. https://www.usenix.org/conference/nsdi24/presentation/wydrowski
2. M. Mitzenmacher, "The Power of Two Choices in Randomized Load Balancing", IEEE Transactions on Parallel and Distributed Systems, 2001.
3. L. Suresh, M. Canini, S. Schmid, A. Feldmann, "C3: Cutting Tail Latency in Cloud Data Stores via Adaptive Replica Selection", NSDI 2015.

## Overview figures

| Figure | File |
|---|---|
| System architecture and how Prequal chooses a server | `figures/design/architecture-overview.jpeg` |
| Load-balancing algorithms compared (RR, Random, WRR, LL, LL-Po2C, YARP-Po2C, Linear, C3, Prequal) | `figures/design/algorithms-comparison.jpeg` |
| Target Docker deployment with network monitor (planned: no `docker/` files yet) | `figures/design/docker-architecture-target.jpeg` |
