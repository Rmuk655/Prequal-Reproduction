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
- delta : For calculating `b_reuse` from formula 
- pool_size : default 16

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