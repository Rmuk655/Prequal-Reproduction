# Prequal + RTT: making Prequal see network delay

Branch `prequal-rtt`. This is our own change to Prequal and is not in the NSDI'24 paper. The `main`
branch keeps the paper's Prequal unchanged.

## 1. Problem

A Prequal probe reply carries the backend's own latency estimate (`latency_us`,
`load_balancer/include/probe.h:13`), measured inside the server. Network delay between the client
and the backend is never part of it. When HCL ranks cold servers by latency, a backend behind a
20 ms longer path looks as fast as a local one. The routed netns smoke test showed this: about half
the queries still went to the far backends (`docs/extension-routed-deployment.md`, Section 4).

## 2. Change

The client already records when it sends each probe. When the reply arrives, it now adds the
measured round-trip time (send to receipt) to the backend's `latency_us` before the probe enters
the pool. A far backend then looks slower by exactly its extra network delay, and HCL prefers near
backends while they are cold. RIF, the hot/cold threshold and every other part of Prequal are
unchanged.

| File | Change |
|---|---|
| `load_balancer/include/probe_manager.h` | `ProbeParams::add_rtt` (default `false`) |
| `load_balancer/src/probe_manager.cpp` | `Pending` stores the send time. `handle_frame` adds `received - sent` in microseconds to `latency_us` when `add_rtt` is on |
| `load_balancer/src/router.cpp` | Reads config key `probe_add_rtt` |
| `workload-generator/src/main.cpp` | Flag `--probe-add-rtt 0\|1` (usage text and known keys) |

Two details:

- A probe whose backend has no latency estimate yet (`latency_stale && latency_us == 0`) is left
  unchanged. HCL uses that pair to fall back to RIF ordering, and adding the RTT would hide it.
- The RTT is visible only if it is shorter than the probe timeout. A slower probe expires and its
  reply is dropped. The test script therefore sets the probe timeout to max(50, 4 x far one-way
  delay) ms for every policy.

With the flag off (the default) the code path is the same as before.

## 3. Setup

`deploy/netns_rtt.sh` runs without sudo: `unshare -rn --fork bash deploy/netns_rtt.sh`. It builds
the same topology as `deploy/netns_test.sh`. The client is in `h1`. The router `r1` forwards between
three bridges. Two near backends sit behind 0.5 ms of one-way `tc netem` delay and two far backends
behind `FAR_MS` (default 10 ms). Delay is applied in both directions, so the far RTT is 2 x `FAR_MS`.
Each backend runs on its own core (`--workers 1`). Each run lasts 20 s, with 3 seeds (201-203) per
point, and compares `prequal`, `prequal --probe-add-rtt 1` and `round_robin`.

Analysis: `python3 experiments/analyze_netns_rtt.py results/netns-rtt/<dir>` writes `summary.csv`
and prints the tables below. Percentiles count every request, so a timeout counts at its latency.
Figure: `python3 experiments/plot_netns_rtt.py` writes `figures/netns-rtt.png`.

All 1,097,376 netns requests in the runs below succeeded: 0 errors, 0 timeouts, 0 dropped.

## 4. Results

Values are means over 3 seeds. Far share is the fraction of queries sent to the two far backends.

### Load sweep, far 10 ms one way (RTT +20 ms)

| qps | Policy | Far share | Mean ms | p50 ms | p90 ms | p99 ms |
|---|---|---|---|---|---|---|
| 200 | Prequal | 0.50 | 13.5 | 16.2 | 23.9 | 28.6 |
| 200 | Prequal + RTT | 0.03 | 4.4 | 3.6 | 5.5 | 24.0 |
| 200 | Round robin | 0.50 | 13.3 | 16.9 | 23.9 | 25.4 |
| 400 | Prequal | 0.53 | 15.0 | 21.4 | 24.5 | 42.4 |
| 400 | Prequal + RTT | 0.09 | 6.2 | 4.0 | 14.7 | 32.0 |
| 400 | Round robin | 0.50 | 13.4 | 20.9 | 23.7 | 29.0 |
| 600 | Prequal | 0.52 | 15.6 | 21.3 | 25.5 | 63.9 |
| 600 | Prequal + RTT | 0.13 | 8.8 | 4.4 | 22.7 | 95.8 |
| 600 | Round robin | 0.50 | 13.2 | 20.6 | 23.5 | 28.4 |
| 900 | Prequal | 0.51 | 17.0 | 19.0 | 29.9 | 47.3 |
| 900 | Prequal + RTT | 0.11 | 7.5 | 5.0 | 21.9 | 30.3 |
| 900 | Round robin | 0.50 | 13.4 | 20.7 | 23.5 | 32.1 |
| 1200 | Prequal | 0.50 | 20.3 | 22.0 | 38.4 | 63.1 |
| 1200 | Prequal + RTT | 0.13 | 9.8 | 7.3 | 23.2 | 33.6 |
| 1200 | Round robin | 0.50 | 13.4 | 20.7 | 23.7 | 30.1 |
| 1600 | Prequal | 0.50 | 26.2 | 24.6 | 50.0 | 78.2 |
| 1600 | Prequal + RTT | 0.21 | 23.6 | 22.4 | 34.5 | 58.9 |
| 1600 | Round robin | 0.50 | 13.8 | 20.7 | 24.1 | 34.6 |

### Delay sweep, 400 qps

| Far one-way delay | Policy | Far share | Mean ms | p50 ms | p99 ms |
|---|---|---|---|---|---|
| 5 ms | Prequal | 0.49 | 8.5 | 9.6 | 18.4 |
| 5 ms | Prequal + RTT | 0.07 | 4.6 | 3.8 | 15.6 |
| 5 ms | Round robin | 0.50 | 8.0 | 10.5 | 15.0 |
| 10 ms | Prequal | 0.53 | 15.0 | 21.4 | 42.4 |
| 10 ms | Prequal + RTT | 0.09 | 6.2 | 4.0 | 32.0 |
| 10 ms | Round robin | 0.50 | 13.4 | 20.9 | 29.0 |
| 20 ms | Prequal | 0.52 | 24.4 | 41.1 | 48.4 |
| 20 ms | Prequal + RTT | 0.07 | 6.7 | 3.8 | 44.7 |
| 20 ms | Round robin | 0.50 | 23.1 | 34.3 | 45.4 |
| 40 ms | Prequal | 0.55 | 47.7 | 81.4 | 90.6 |
| 40 ms | Prequal + RTT | 0.07 | 9.6 | 3.8 | 84.7 |
| 40 ms | Round robin | 0.50 | 43.1 | 13.9 | 85.1 |

### Localhost check (no network delay, 600 qps, seeds 201-202)

| Policy | Mean ms | p50 ms | p99 ms |
|---|---|---|---|
| Prequal | 4.7 | 3.4 | 29.8 |
| Prequal + RTT | 3.6 | 3.2 | 12.3 |

On loopback the RTT is tens of microseconds, so the flag changes the ranking very little. The
p50 values match. The p99 gap is within the run-to-run noise seen on WSL.

## 5. Analysis

1. **Plain Prequal is RTT-blind.** Its far share stays at 0.49-0.55 at every load and every
   delay, the same as round robin. Its mean latency is never better than round robin's in this
   setup (13.5 vs 13.3 ms at 200 qps, 47.7 vs 43.1 ms at 40 ms delay).
2. **Prequal + RTT moves the median query to the near path.** The far share drops to 0.03-0.13 up
   to 1200 qps. p50 falls from about 21 ms to 4-7 ms at far 10 ms. From 200 to 1200 qps and across the delay sweep, mean latency falls
   by 44-80% against plain Prequal: 15.0 to 6.2 ms at 400 qps, and 47.7 to 9.6 ms at 40 ms delay. The gain
   grows with the delay, because the near-path latency stays at about 4 ms while the far path gets
   slower.
3. **It still uses the far backends when the near ones heat up.** The far share rises with load:
   0.03 at 200 qps, 0.13 at 1200 qps, 0.21 at 1600 qps. This is HCL working as designed. Once the
   near servers' RIF goes above the Q_RIF threshold they become hot, and the far servers are
   picked by RIF. The method does not send all traffic to the nearest servers.
4. **The tail is set by the far path.** About 7-13% of queries still go far, so p99 stays close
   to the far RTT (44.7 ms at 20 ms delay, 84.7 ms at 40 ms). It is still at or below plain
   Prequal's p99 at most points. Round robin has a lower p99 than both Prequal variants at several
   loads. Server-side latency suggests why: in this 4-server test Prequal concentrates queries
   on the servers it ranks best and their queues grow (in a 600 qps check, server-side p99 was
   about 24 ms under Prequal and 4 ms under round robin). The 600 qps p99 for Prequal + RTT (95.8 ms) comes mostly from one
   seed (range 32-163 ms), so it is noise, not a trend.
5. **At 1600 qps the gain is mostly gone.** The near backends are hot most of the time, so
   selection is mostly by RIF and the RTT term matters less. Mean latency is 23.6 vs 26.2 ms, and
   both lose to round robin (13.8 ms). This load is past where Prequal works well with only 4
   servers.

## 6. Limitations

- One host (WSL), 4 backends, emulated delay. Ping jitter on the far path was large (for example
  RTT min/avg/max 21/34/58 ms at 10 ms one way), which makes p99 noisy. Mean, p50 and far share
  were stable across seeds.
- The measured RTT also includes client-side delay, such as a probe worker briefly blocked on
  another connection and the backend reader thread's wake-up time. It is an end-to-end probe RTT,
  not pure network delay.
- Only RTTs below the probe timeout are seen. The script raises the timeout with the delay. In a
  real deployment the timeout must stay above the largest path RTT.
- No N=100 run and no loss sweep for this change.
