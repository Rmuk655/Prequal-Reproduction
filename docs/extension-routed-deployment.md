# Optional extension: Prequal over a routed multi-hop network

| Item | Value |
|---|---|
| Owner | Hari |
| Status | Smoke test and hping3 cross-traffic run done (laptop WSL); no further runs planned |
| Code change | Integration only: shell scripts in `deploy/`; no change to the C++ binaries |

## 1. Motivation

All main runs put clients and backends on `127.0.0.1`, so every backend has the same near-zero RTT. Real deployments spread replicas over racks and clusters. This extension runs the unchanged binaries across a small routed topology (modelled on the CS3530 routing lab) with different `tc netem` delays per path, and asks: when backends sit behind paths with different RTTs, does Prequal keep its advantage, and does it move load toward near backends?

References: Prequal paper, `ip-netns(8)`, `tc-netem(8)`, the CS3530 routing-lab assignment.

## 2. What already works

| Component | Fact |
|---|---|
| `backend_server` | Binds to any address with `--host` |
| `workload_generator` | Takes `--servers HOST:PORT,...`; Prequal is client-side |
| Policies | `random round_robin wrr least_loaded ll_po2c yarp_po2c linear c3 prequal`; RIF-only is `linear --linear-lambda 1` |
| Not supported | `experiments/run_experiment.py` hardcodes `127.0.0.1`, and `network_monitor.py` captures on loopback, so the deploy scripts start the binaries themselves |

## 3. Topology

Network namespaces, veth pairs and Linux bridges on one host (laptop WSL).

```
 ns h1 (clients + Prequal) 10.0.1.10      ns x1 (hping3) 10.0.1.20
        \                                   /
         bridge br1 (10.0.1.0/24) -- ns r1 (router, ip_forward=1)
                                      |                 |
                         br2 10.0.2.0/24 "near"   br3 10.0.3.0/24 "far"
                         b1 .11, b2 .12           b3 .11, b4 .12
```

Delay: near 0.5 ms one way, far 10 ms one way (netem on the router egress and on each backend), `limit 100000` so netem itself does not drop. The far link can also be rate limited (20 Mbit/s, 1000-packet queue) for the cross-traffic run. If netem drops appear in `tc -s qdisc`, raise `limit`.

Rootless alternative (no sudo, e.g. the IITH server): run everything inside `unshare -rn --fork sh script.sh`, create each host with `unshare -n sleep infinity & P=$!` and address it by PID (`ip link set X netns $P`, `nsenter -t $P -n <cmd>`). Verified 2026-11-06: netem, veth and bridges work on both machines. Write `ip link add name X type veth peer name Y` (without `name`, short names fail).

## 4. Scripts and results

| Script | What it does | Result |
|---|---|---|
| `deploy/netns_test.sh` | Builds the topology, pings, runs prequal, round_robin and RIF-only for 10 s at 200 qps with 4 real backends, deletes everything (about 40 s; `sudo bash deploy/netns_test.sh`) | Ping near/far RTT 1.3 / 20.9 ms; all requests ok; Prequal far share 0.50-0.53 (it does not prefer near backends, because the probe `latency_us` is the backend's own estimate and excludes network RTT); a RIF-only p99 of 179 ms in one run was noise (34 ms on rerun) |
| `deploy/netns_crosstraffic.sh` | Prequal and WRR, cross-traffic off/on, seeds 301-303, 60 s at 200 qps; hping3 UDP at about 120% of the far link | Mild effect, no failures; WRR p90 24 to 79 ms, Prequal flat; link barely congested. See slide 8 of `docs/slides/presentation.md` |
| `deploy/netns_summary.py` | Per policy and condition: mean (min-max) over seeds of p50/p90/p99/p99.9 and far share | Used by the script above |

With about half the queries on a path 20 ms longer, p50 jumps between the near and far latency groups, so report the mean, far share and p90/p99, not p50. Clean up an interrupted run with `sudo ip -all netns delete; for b in br1 br2 br3; do sudo ip link del $b; done`.

## 5. Hypotheses (tested only in the smoke test and the cross-traffic run)

round robin keeps 50% on the far path, so its p50 and p99 rise by about 2 x delay; RIF-only shifts load only after far backends accumulate RIF; plain Prequal behaves like round robin plus RIF balancing with respect to the network (first test agrees); far probes arrive later and may be skipped (probe timeout 200 ms). Report results as measured, including any where Prequal does not win.
