# Architecture
## Common tools

1. Clock utils
  - For measuring latency (in probe responses, query latency etc.) and timing experiments
2. Transport Layer protocol abstraction
  - Since project expects us to build everything from scratch, and not use existing libraries for TCP and such, a custom TCP handler. Can add UDP and others in future. Pluggable
3. System utils
  - For measuring system metrics (cpu utilization, mem usage) in server replicas
4. Experiment utils ? Functions for calc p99, p99.9, p50 etc?
5. Random utils
  - For client side, I need it. Similar to python choice() is one main thing I can see. **@Krishnan**, does your server/antagonist setup require some random related funcs? Then we could have it common

## Common configuration

Config (experiment level)
- no_clients : Number of clients
- no_replicas : Number of server replicas
- client_workload metrics (not decided yet)
- antagonist metrics??? **@Krishnan**

Config metrics (probing)
- r_probe : Num of probes per query (power of d. This is d val)
- r_remove : Num of probes removed per query
- Q_rif : Quantile val of estimated RIF distribution
- delta : For calculating `b_reuse`: `b_reuse = max(1, (1 + delta) / ((1 - pool_size/no_replicas) * r_probe - r_remove))`, randomly rounded to floor/ceil. Paper uses delta = 1
- pool_size : default 16
- max_probe_age : probes older than this are removed (paper: 1s)
- max_idle_time : issue probes if no query arrived for this long (idle probing)
- probe_mode : `async` or `sync` (both in scope, compared in experiments)
- probe_timeout : sync mode only, wait at most this long for d-1 probe replies (paper: 1-3ms)

## Load balancer behaviours that must exist
- Idle probing: probe_manager issues probes after `max_idle_time` without queries
- `RIF++`: after selecting a replica, increment the RIF of that replica's pooled probe (latency unchanged)
- Sync mode: on each query send `r_probe` probes to random replicas, select once d-1 replies arrive (or `probe_timeout`), fall back to random if too few replies
- Async mode: select from the pool, never block on the network

## Baseline policies
Required: random, round_robin, wrr, least_loaded, ll_po2c, prequal (async and sync).
Optional, add only if time permits (paper Fig 7 also compares these): Linear, C3, Yarp-Po2C. Currently out of scope.

## Data structures

```cpp
struct probe_response_t {
  int32_t rif;
  double latency; 
};

struct probe_response {
  char* data;
  size_t size;
}
```