# Prequal Reproduction: Load Balancing on Probed Load Signals

CS3530 Computer Networks, course project. 10 slides, about 15-20 minutes.
Images are relative to the repo root.

---

## 1. Problem statement: why tail latency at YouTube scale

- YouTube serves billions of requests per day through many replicas of each service. A user waits on the *slowest* of the many RPCs behind one page, so p99 and p99.9 latency matter more than the mean.
- Classic balancing keeps CPU *even* (weighted round robin from periodic CPU telemetry). Under bursty load and noisy neighbours, an even CPU can still hide long queues on some replicas.
- Google's Prequal (NSDI 2024, deployed on YouTube) balances on two live signals instead: **requests-in-flight (RIF)** and **estimated latency**, collected by asynchronous probes.
- **Our question:** does Prequal's tail-latency advantage over WRR and other common rules hold when we rebuild it from scratch and run it on real Linux hosts and sockets?
- **Inspiration and benchmark:** the Prequal paper (Wydrowski et al., NSDI 2024) and its YouTube deployment. The benchmark we miniaturize is the paper's own testbed comparison against WRR and other production rules (C3, YARP, power-of-two-choices).
- **Scope:** reproduce paper Figure 6 (load ramp, Prequal vs WRR) and Figure 7 (nine selection rules at 70% and 90% load). Add packet-level network analysis of the probe traffic.

Speaker note: real-world motivation first, then the precise claim we test.

---

## 2. System design

![System architecture](figures/design/architecture-overview.jpeg)

- **Client:**
  - arrival generator (Poisson), router, pluggable selection policy;
  - probe pool (up to 16 probes) filled by a background ProbeManager.
- **Backends (C++):**
  - RPC reception, worker threads and a probe-handler thread;
  - a RIF and latency tracker;
  - an antagonist thread that varies the CPU available to each replica.
- **Wire:** plain TCP sockets carrying three message types: QUERY (work), PROBE (load query) and TELEMETRY (WRR/YARP reports).

---

## 3. Module implementation: the selection rules

![Load balancing algorithms](figures/design/algorithms-comparison.jpeg)

- **Prequal (HCL):**
  - probes 3 random replicas per query (`r_probe = 3`) and keeps a pool of 16;
  - labels replicas *hot* if their RIF is above a quantile, and picks the lowest-latency *cold* replica.
- **Baselines:**
  - RoundRobin and Random;
  - WeightedRR (CPU telemetry);
  - LeastLoaded and LL-Po2C (client-local outstanding counts);
  - YARP-Po2C (polled load);
  - Linear (RIF × α + latency) and C3.
- **Fair comparison:** all policies run on the same backend binary, the same client and the same seeds. Only the selection rule changes.

---

## 4. Integration and experimental design

![WSL experimental layout](figures/design/wsl-experimental-layout.jpeg)

- **Setup:** 100 backends and 100 client workers on one Linux host (WSL2).
  - 8 cores are shared by the backends (about 13 per core) and 1 core runs the client.
  - Each backend gets its own cgroup v2 CPU quota (`systemd-run --user`), so replicas compete like real tenants.
- **Time scaling:** the paper's reference times are stretched by 18.5x (Fig 6) and 16.8x (Fig 7). All results are reported in reference time (wall time ÷ scale).
- **Caveat:** the optional packing-preflight screen (matched pilot runs) was not run, so the plots are titled "Scaling UNVALIDATED". Scaling is checked instead by the fitted time scale (18.5x for Fig 6, 16.8x for Fig 7) and the per-window CPU panel, and paper fidelity is not claimed.
- **Small fleet as a cross-check:** 9 and 10 backends at about 1.1x scale (IITH server).
- **End-to-end checks:**
  - warmup is excluded from measurement;
  - the 5 s reference deadline counts as a failure;
  - every phase is validated (request counts, CPU per window);
  - one command (`experiments/reproduce_scaled.py`) runs Fig 6, then Fig 7, then the network analysis.

---

## 5. Performance evaluation: Figure 6 (load ramp, N = 100)

![Figure 6, N=100](figures/fig6-load-ramp-n100-s301-303.png)

| Load | Prequal p99 (ms) | WRR p99 (ms) | Note |
|---|---|---|---|
| 25% | 82 | 95 | |
| 50% | 57 | 54 | |
| 70% | 62 | 82 | |
| 80% | 63 | 102 | |
| 100% | 77 | 190 | |
| 120% | 77 | 1,955 | |
| 140% | 91 | 5,000 | WRR: 46,380 timeouts |
| 160% | 102 | 5,000 | WRR: 148,673 timeouts |

- Prequal holds p99 near 100 ms up to 160% of nominal capacity, with zero timeouts. WRR's tail grows from 80% load and collapses past 100%.
- Plotted as means of five 1 s windows over 3 seeds (301-303), with min-max shading. The plot starts at 50% load; the 25% row is from the summary table.


---

## 6. Performance evaluation: Figure 7 (selection rules)

![Figure 7, N=100](figures/fig7-selection-rules-n100-s301-303.png)

| Policy | 70% p90 / p99 (ms) | 90% p90 / p99 (ms) |
|---|---|---|
| Prequal | 12 / 49 | 14 / 59 |
| C3 | 12 / 39 | 14 / 45 |
| Linear | 12 / 51 | 19 / 87 |
| LL-Po2C | 26 / 82 | 58 / 184 |
| LL-random | 29 / 97 | 46 / 155 |
| YARP-Po2C | 23 / 132 | 25 / 179 |
| Random | 30 / 106 | 80 / 354 (110 timeouts) |
| WeightedRR | 32 / 170 | 69 / 283 |
| RoundRobin | 33 / 175 | 97 / 448 |

- Prequal's p99 is 2-8x lower than every non-probing rule, 3.5-7.6x lower than WRR and RR; only Random times out (110 requests at 90%).
- C3 is on par with Prequal here (70%: p99 39 vs 49 ms; 90%: 45 vs 59 ms), so Prequal's advantage over C3 is not shown at this scale. The C3 70% seed 301 trial is a rerun (refitted scale 19.2x: p50 4.5 ms, p90 14.5 ms, p99 48 ms, zero failures).
- **Small fleet** (`figures/fig7-selection-rules-n9-small-fleet.png`, n10): Prequal has the lowest p99 (about 365-390 ms). RR, Random and WRR go above 1.3 s.

**Network dump at the same runs (Prequal, 70% load):**

| Fig 6 capture | Fig 7 capture |
|---|---|
| ![](figures/network-analysis/fig6-n100-s301-303/fig6-n100-ramp-r0-network-prequal-7.png) | ![](figures/network-analysis/fig7-n100-s301-303/fig7-n100-prequal-70-r0-network-prequal-0.png) |

---

## 7. Statistical rigor and run reliability

| Run | Seeds | Measured requests | Min per phase per seed | Wall time |
|---|---|---|---|---|
| Fig 6, N = 100 | 301-303 (54 phases) | 6,991,112 | 36,925 | 8.6 h |
| Fig 7, N = 100 | 301-303 (54 trials) | 8,069,445 | 130,271 | 8.1 h |
| Fig 6, N = 9 / 10 | 3 each | 859,940 / 956,006 | 9,928 / 11,023 | about 0.5 h each |
| Fig 7, N = 9 / 10 | 201-203 (54 trials each) | 871,938 / 970,101 | 14,079 / 15,689 | 0.6 h each |

- **Total:** about 18.7 M measured requests, over about 19 h of measured runs, and 3 seeds per configuration. Each seed changes the arrivals, the probe choices and the antagonist pattern.
- **Sample-size rule:**
  - estimating pX needs at least 10 samples beyond it;
  - p99 needs ≥ 1,000 requests and p99.9 needs ≥ 10,000;
  - every Fig 7 trial has ≥ 14,079 requests, and every N = 100 Fig 6 phase has ≥ 36,925, so p99 and p99.9 are both supported.
- **Fig 6 windows:** a 1 s window holds about 3,700 requests per seed. Each plotted point averages 5 windows (about 18,500 requests per seed) and then 3 seeds, so it rests on about 55,000 requests.
- **Reliability:** the per-seed p99 dots and min-max whiskers overlap tightly for the probe-based rules. The ranking of Prequal, C3 and Linear above WRR and RR is the same in every seed and at both fleet sizes.

---

## 8. Network analysis (Prequal)

![Network monitoring architecture](figures/design/network-monitoring.png)

- **Monitoring is outside the system under test:**
  - a separate tcpdump process (a restricted copy with `cap_net_raw`) passively captures the loopback interface;
  - TShark and our Lua dissector (`metrics/prequal_rpc.lua`) decode QUERY, PROBE and TELEMETRY offline;
  - `experiments/analyze_network.py` turns them into rates and plots;
  - no code in the client or the backends changes.
- **Bounded samples:** each capture is 10 s or 100k packets, taken at 70% load in the middle of the measurement window.
- **Probe overhead:** PROBE/QUERY = **3.00-3.01** in every capture, exactly `r_probe = 3`.
  - Fig 6: about 2,800-2,880 queries and 8,410-8,660 probes per 10 s.
  - Fig 7: about 3,080-3,150 queries and 9,240-9,460 probes.
  - Prequal puts about 22-25k packets per 10 s on the wire, about 4x the non-probing rules (about 5.5-6.3k).
- **WRR/YARP telemetry is bursty, not steady:**
  - reports arrive as rounds of 100 × 100 = 10,000 messages;
  - one round about every 12 s wall time, budget-matched to Prequal's probe rate;
  - a 10 s capture therefore sees either no round or exactly one (10,000 reports and 10,000 replies): 5 of the 6 WRR captures caught one;
  - YARP-Po2C probes arrive the same way: 10,000 per capture.

![Prequal pool diagnostics, 70%](figures/network-analysis/fig6-n100-s301-303/fig6-n100-ramp-r0-prequal-0.7-diagnostics.png)

- **Pool and probe freshness:**
  - the probe pool stays full (about 16 probes);
  - most selected probes are under 1 s old, with a tail to about 5 s;
  - 15-20% of picks reuse an already-used probe;
  - the pool never fell back to random.
- **Routing:** requests spread unevenly across the 100 replicas (about 1-4 requests/s each at 70%). This is load-aware routing, not an equal share.
- **At 160% overload (seed 301):**
  - the probe pool stays full (16) with only two brief dips, and selected report ages are shorter (most under 500 ms, the tail ends near 2 s) because more probes return per second;
  - routing splits in two: about half the replicas get about 9-10 requests/s, the others only about 2;
  - 20% of picks reuse a probe;
  - Prequal still has zero timeouts here, while WRR times out on 148,673 requests.
- **Fig 7 capture, 70% (seed 301):** about 9,240-9,460 probes against about 3,080-3,150 queries in each 10 s sample, with zero telemetry.

**(Near-) real-world deployment: technologies used** (ProjectOrientation categories):

| Category | Used |
|---|---|
| Raw coding | TCP sockets |
| Virtualization | Linux hosts (WSL2, IITH server), cgroup v2 isolation |
| Software | tcpdump, TShark with a Lua dissector |
| Emulation | Linux netns + veth + bridge routed topology with `tc netem` (RTT 1.4 / 21 ms near/far at idle, 2 hops via router) |
| Traffic packet generator | hping3 UDP cross-traffic on the far path (see below) |

**Cross-traffic experiment (hping3, routed netns topology):**
- **Setup:** client and a traffic generator on one subnet, a router, two near backends (0.5 ms) and two far backends (10 ms, 20 Mbit/s bottleneck). The generator sends two `hping3` UDP streams (1,200 B, about 24.5 Mbit/s offered) at the far backends. Each cell is 3 seeds (301-303) × 60 s at 200 qps, about 36,000 requests.

| Policy | Cross-traffic | Failures | Far share | p50 | p90 | p99 | p99.9 (ms) |
|---|---|---|---|---|---|---|---|
| Prequal | off | 0 | 0.52 | 21 | 26 | 87 | 198 |
| Prequal | on | 0 | 0.47 | 16 | 29 | 42 | 131 |
| WRR | off | 0 | 0.50 | 20 | 24 | 156 | 337 |
| WRR | on | 0 | 0.51 | 22 | 79 | 254 | 339 |

- **Result:** with cross-traffic WRR's p90 rises 3x (24 → 79 ms) and p99 about 1.6x; Prequal's p90 barely moves (26 → 29 ms) and its p99 does not rise, and its far share drops slightly (0.52 → 0.47). No request failed in any cell.
- **Caveats:** the link did not saturate (0 queue drops, ping to the far backends rose only 20.9 → 21-33 ms), so this is mild congestion. Seeds differ widely (WRR p99 29-408 ms with no cross-traffic), so the differences are suggestive, not significant. Prequal's lower p99 with cross-traffic is within that spread.
- **Visible on the wire:** in one seed (303) 3,995 of 36,431 Prequal probes (11%) failed under cross-traffic, against 3-115 per run otherwise.

---

## 9. Conclusion

- **Reproduced:** Prequal keeps p99 near 100 ms up to 160% load with zero timeouts, while WRR collapses past 100%.
- **Figure 7 ranking holds** at N = 100 and N = 9/10: the probe-based rules (Prequal, C3, Linear) beat the CPU- and count-based rules by 3-8x at p99.
- **Cost is visible on the wire:** exactly 3 probes per query, about 4x the packets. Each probe is a small RPC, and that buys a large cut in tail latency.
- **Real deployment:**
  - 100 real processes and real TCP sockets, with cgroup CPU contention;
  - packet capture outside the system;
  - a routed netns topology with netem.
- **Future work:** a traffic generator for cross-traffic, and multi-host runs.

---

## 10. References and backup

1. B. Wydrowski, R. Kleinberg, S. M. Rumble, A. Archer. "Load is not what you should balance: Introducing Prequal." USENIX NSDI 2024.
2. L. Suresh, M. Canini, S. Schmid, A. Feldmann. "C3: Cutting Tail Latency in Cloud Data Stores via Adaptive Replica Selection." USENIX NSDI 2015.
3. M. Mitzenmacher. "The Power of Two Choices in Randomized Load Balancing." IEEE TPDS, 2001.
4. Microsoft YARP (Yet Another Reverse Proxy) documentation: load balancing policies.
5. Linux man pages: tcpdump(8), tshark(1), ip-netns(8), tc-netem(8), cgroups(7), systemd-run(1); hping3(8).

- Paper vs ours: time-scaled shared-core reproduction vs YouTube production. Absolute latencies differ, but the trends and rankings match.
- Repro command: `python -m experiments.reproduce_scaled --servers 100 --clients 100 --server-cores 8 --workers 1 --capture-seconds 10 --keep-raw --seeds 301 302 303`
- Backup figures: `figures/fig6-load-ramp-n10-small-fleet.png`, `figures/fig7-selection-rules-n10-small-fleet.png`, `figures/network-analysis/`.
