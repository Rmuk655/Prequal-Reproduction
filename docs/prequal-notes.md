# Notes (Hari)

## Prequal implementation details
Google WRR
- WRR policy works well at Google. It uses smoothed historical statistics on each replica’s goodput, CPU utilization, and error rate to periodically compute individual per-replica weights.
- When no errors, $w_i = q_i / u_i$
  - $q_i$ is QPS
  - $u_i$ is CPU util of replica

Prequal Load balancing signals -> RIF and Latency

**Design Goals (Prequal)**
1. Minimal probing overhead : No of probes PER query ~> const, Latency estimation ~> lightweight
  - O(1) / O^~(1) on update per query
2. Probing should not be on query's critical path (Asycn probing) : If query at time t, using probe results till time t to estimate next 
3. Minimize tail latency : Prequal policy handles this by removing bad replicas from replica selection
4. Limit RAM footprint on replicas : Prequal policy handles this by not assigning replicas with high RIF, even with low latency

**Note** : Paper discusses synchronous probing, and said its results were good for prequal, so they expect the overhead of async probing should more than compensate with the results of prequal. **Sync mode is in scope for this project** (see "Synchronous Mode" below), and we compare Sync vs Async. In Sync, the paper sets a probe timeout (3ms for YouTube, 1ms elsewhere at Google).

**Probing rate**
- `r_probe` probes issued per query
- issue probes after some fixed idle time (`max_idle_time`): if no query arrived for that long, the client issues probes anyway, so the pool never goes stale during quiet periods. Effective probing rate = max(`r_probe` x query_rate, minimum probing rate). **Must be implemented in `probe_manager`.**
- Probing rate = `r_probe` x (query_arrival_rate)
- Linking to query_arrival_rate is imp since, we only need to make decisions at that rate. Too many decisions/probes wastes cpu, and too less means stale probe info
- Probe destn -> Sampled uniformly at random without replacement. 

**Load signals**
- *Query Latency* : Time from Query arrival from Stubby -> till Query response back.
- During the above interval, Query contributes to RIF count
- They do not try to capture Network latency SINCE they are in doing this in the same datacenter.
- Fiber / Thread scheduling for jobs, instead of worker based jobs scheduling is more common.
- Responding to probe requests
  - Data collection by server record manager -> For each query, records (`query_latency`, RIF value at the time of query arrival)
  - On request, Latency -> reports median latency of most recent latency values new current RIF, RIF -> Current RIF.
- Per query overhead of maintaining these DS is small
- At moderate-to-high rates, these reports are pretty accurate to a hundredths of a second , paper says.

**Probe pool**
- A Pool of `Reponses` to use for replica selection
- Pool size -> Paper says 16 is good, and benefits of increasing are modest

**Replica Selection**
- Ideally, balance Latency metric across replicas. RIF matters since without RIF and balancing on Latency increases RIF in some replicas, and in high per-query memory usage jobs, RAM ~ Const + RIF * per_query_mem_state_size. So, more RIF => More RAM usage => Could become bottle neck.
- (HCL) technique. Label pool elements as HOT or COLD. HOT if RIF exceeds certain Quantile of estimated RIF distribution in pool.
  - If all probes - Hot => Lowest RIF replica chosen
  - Else, Cold probe with lowest latency.
- Experiments suggest Q_rif \in (0.6, 0.9) is good.

- If pool empty, Uniformly random replica selection
- From experiment, this method is good if pool occupancy drops below 2

**Probe reuse and removal**
AVOID
1. Staleness : Too old load signals
2. Depletion : Pool tending to empty
3. Degradation : Selection bias towards higher load

- Depletion : Fixed by reusing a probe. A probe is reused `b_reuse` times (formula below)
- Staleness : Time limit on probes (paper uses 1 second, `max_probe_age`). When the client sends a query to a replica, it increments the RIF stored in that replica's pooled probe (`RIF++`), but does not change its latency estimate. **`RIF++` must be applied in `router`/`probe_pool` right after selection.** A new probe that would overflow the pool drops the oldest probe.
- Degradation : Using power-of-d-choices theory. Refer removal point
- Removal done using 2 rules. Chosen alternately
  - Remove oldest probe
  - Remove probe deemed worst by replica ranking
    - If atleast one probe hot -> Remove the one with highest RIF
    - Else (all cold) -> Remove the one with higest latency
- The above rule is run under this parameter -> `r_remove` : Delete that many probes per query (Its a rate).
- Additional removal rules : If probes add exceed maximum limit of pool. remove oldest. If exceeds time or reuse budget, removed.

**Reuse budget formula (paper Eq. 1)**

```
b_reuse = max( 1 ,  (1 + delta) / ( (1 - m/n) * r_probe - r_remove ) )
```
- `m` = max pool size (16), `n` = number of replicas, `r_probe` = probes per query, `r_remove` = probes removed per query
- `delta` > 0 = net rate at which probes accumulate in the pool (paper uses `delta` = 1)
- `b_reuse` is always >= 1. If fractional, randomly round to floor or ceil with probability equal to the fractional part, so the expectation is preserved
- Paper defaults: `r_probe` = 3, `r_remove` = 1, `Q_RIF` = 2^-0.25 ~= 0.84, `delta` = 1, `m` = 16, probe max age 1s
- Example: n = 100, m = 16, r_probe = 3, r_remove = 1, delta = 1 gives b_reuse = 2 / (0.84*3 - 1) = 2 / 1.52 ~= 1.32
- Denominator must stay > 0 (i.e. `r_probe` large enough); validate in config
- `r_remove` may also be fractional: remove floor or ceil deterministically so the average rate is `r_remove`

**Synchronous Mode** (IN SCOPE, implemented alongside async)
- Async is good when CPU util of Probing << CPU util for query processing
- Sync Mode : When query asked, send probes then to d random replicas, and when we recieve d - 1 probes, we use above replica selection rules.
- Sync mode PROS : Manipulated probe response by replica, when it thinks it can finish that query fast (due to mem cached, example from paper), say reducing reported latency by 10x in such cases.

**Error aversion to avoid sinkholing**
- Prequal has some heuristics to avoid this. Avoided in this discussion

# Notes (Krishnan)

<You can type your obs here krishnan>