# Optional extension: Prequal over a routed multi-hop network

| Item | Value |
|---|---|
| Owner | Hari |
| Status | Optional, not started |
| Deadline | Before the final evaluation (2026-11-19), or drop it |
| Code change | Integration only: one shell script, plus a small optional runner flag |

## 1. Motivation

Every run so far puts the clients and all backends on `127.0.0.1`, so every backend has the same,
near-zero network RTT. Real deployments of Prequal (YouTube, in the paper) spread replicas across
racks and clusters, so paths differ in RTT and loss. The course orientation also asks for
near-real-world deployment and lists "Linux hosts, Linux bridge, VyOS" and raw sockets as examples.

This extension runs the unchanged binaries across a small routed topology modelled on the
CS3530 routing lab (A1 `routing-lab`, A2 VyOS topology). It puts different delays on different
paths with `tc netem` and asks a question the paper does not test:

> When backends sit behind paths with different RTTs, does Prequal (which ranks probes by RIF and
> measured latency) keep its advantage over RIF-only and round robin? Does it move load toward
> the near backends, and by how much?

References to add: the Prequal paper (already cited), Linux `ip-netns(8)`, `tc-netem(8)`, and the
CS3530 routing-lab assignment as prior work by the team in this course.

## 2. What already works without changes

| Component | Fact | Where |
|---|---|---|
| `backend_server` | Binds to any address via `--host`; transport uses `getaddrinfo` | `backend/src/main.cpp`, `common/src/transport_tcp.cpp` |
| `workload_generator` (clients and load balancer; Prequal is client-side) | Takes `--servers HOST:PORT,...`, so remote endpoints work | `workload-generator/src/main.cpp` |
| Policies | `random round_robin wrr least_loaded ll_po2c yarp_po2c linear c3 prequal`; RIF-only = `linear --linear-lambda 1` | `experiments/run_experiment.py:28` |
| Clock | `--start-us` is a monotonic timestamp. Namespaces on one host share the clock, so it still works | n/a |

What does not work out of the box: `experiments/run_experiment.py` hardcodes `127.0.0.1` when
starting backends and building the endpoint list (around lines 403-447), and
`experiments/network_monitor.py` captures on loopback.

## 3. Topology

Built with network namespaces, veth pairs and Linux bridges on one Linux host (the laptop's WSL
or the IITH server if sudo is available). Each namespace is a "host" with its own interfaces,
routes and `tc` qdiscs. There are no VMs, so it fits in RAM and comes up in about a second for the
demo.

```
            ns h1  (workload_generator: clients + Prequal)
            veth h1-eth0  10.0.1.10/24, gw 10.0.1.254
                 |
            bridge br1 (10.0.1.0/24)
                 |
            ns r1  (router, net.ipv4.ip_forward=1)
            r1-eth0 10.0.1.254   r1-eth1 10.0.2.1   r1-eth2 10.0.3.1
                 |                        |
          bridge br2 (10.0.2.0/24)  bridge br3 (10.0.3.0/24)
          "near" path               "far" path
                 |                        |
      ns b1 10.0.2.11              ns b3 10.0.3.11
      ns b2 10.0.2.12              ns b4 10.0.3.12
      (gw 10.0.2.1)                (gw 10.0.3.1)
```

- Start with 4 backends (2 near, 2 far). Scale to 8 (4+4) if the cores allow, keeping one backend
  per physical core like the localhost runs.
- Optional second router (h1 -> r1 -> r2 -> far backends) to match the 3-hop lab path. It is not
  needed for the result, but makes `traceroute` look like the lab for the demo.
- IPv6 variant (optional): add `10:0:N::/64` addresses as in the lab and pass `[addr]:port`
  endpoints. Verified 2026-11-06: `config::parse_endpoints` handles `[addr]:port`
  (`common/src/config.cpp:168`), and `backend_server --host ::1` plus
  `workload_generator --servers "[::1]:9100" --policy prequal` ran with 0 failed probes.

### Delay and loss placement

Apply `netem` on the router's egress interface toward each subnet, in both directions so RTT =
2 x delay:

```sh
# far path, one-way 10 ms -> RTT +20 ms
ip netns exec r1 tc qdisc add dev r1-eth2 root netem delay 10ms
ip netns exec b3 tc qdisc add dev b3-eth0 root netem delay 10ms   # repeat for b4
# change during the sweep
ip netns exec r1 tc qdisc change dev r1-eth2 root netem delay 20ms
# optional loss
ip netns exec r1 tc qdisc change dev r1-eth2 root netem delay 10ms loss 0.1%
```

Note that netem's default queue limit (1000 packets) can add its own queueing at high QPS; set
`limit 100000` if any drops appear in `tc -s qdisc`.

## 4. Implementation steps

### Step 0: run the existing smoke test (`deploy/netns_test.sh`)

A working starting point is already committed. It builds the topology, adds netem, pings, runs
traceroute, starts 4 real backends, runs prequal, round_robin and RIF-only for 10 s each at
200 qps, prints per-server counts and the far share, and then deletes everything.

```sh
# from the repo root, on the laptop (WSL). Build first if build/ is missing or stale:
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release && cmake --build build -j
sudo bash deploy/netns_test.sh            # about 40 s, asks for the sudo password
less results/netns_test.log               # same output, saved (results/ is git-ignored)
# if a run was interrupted with Ctrl-C and something is left behind:
sudo ip -all netns delete; for b in br1 br2 br3; do sudo ip link del $b 2>/dev/null; done
# optional: install traceroute (the script falls back to tracepath)
sudo apt install -y traceroute
```

To change the delays, edit the `netem delay` lines (near 0.5 ms, far 10 ms). To change the load,
edit `--qps 200 --duration 10s` in the policy loop. Policy names and flags are listed in
Section 2.

Example for one manual run inside the topology, while the script is paused (for example after
adding `read -p "press enter"` before `== DONE`), from another terminal:

```sh
sudo ip netns exec h1 ./build/workload-generator/workload_generator \
  --servers 10.0.2.11:9000,10.0.2.12:9000,10.0.3.11:9000,10.0.3.12:9000 \
  --policy prequal --qps 200 --duration 10s --seed 202 --out results/netns-prequal-s202.csv
sudo ip netns exec r1 tc qdisc change dev r1e2 root netem delay 20ms limit 100000   # far 20 ms
sudo ip netns exec h1 ping -c 3 10.0.3.11
```

### Step 1: `deploy/netns_topology.sh` (new file, about 80 lines of shell)

Split `deploy/netns_test.sh` into reusable subcommands:

Subcommands:

| Command | Does |
|---|---|
| `up [NEAR] [FAR]` | Create namespaces `h1 r1 b1..bN`, bridges `br1 br2 br3`, veth pairs, addresses, default routes, `ip_forward` on r1, `lo` up in every namespace |
| `delay NEAR_MS FAR_MS [LOSS%]` | Install or change the netem qdiscs on both directions |
| `check` | `ping -c 3` and `traceroute` from h1 to every backend; print `tc -s qdisc` on r1 |
| `down` | Delete namespaces and bridges (idempotent, safe to run twice) |

Skeleton for one link:

```sh
ip netns add b1
ip link add b1-eth0 type veth peer name b1-br
ip link set b1-eth0 netns b1
ip link set b1-br master br2 up
ip netns exec b1 ip addr add 10.0.2.11/24 dev b1-eth0
ip netns exec b1 ip link set b1-eth0 up
ip netns exec b1 ip link set lo up
ip netns exec b1 ip route add default via 10.0.2.1
```

### With sudo (primary method, tested on the laptop 2026-11-06)

Run the script with `sudo bash ...` on the laptop (WSL). Named namespaces, `ip netns exec`, bridges
in the root namespace and `taskset` all work as written in Step 2. One `sysctl
net.bridge.bridge-nf-call-iptables=0` (ignore it if absent) keeps iptables away from bridged frames.
A `trap cleanup EXIT` that kills `ip netns pids` and deletes the namespaces and bridges keeps
repeated runs clean.

Test topology: h1, r1, near b1 and b2 at 0.5 ms one way, far b3 and b4 at 10 ms one way. 4 real
backends, 10 s at 200 qps per policy, seed 201. This is a single short run at low load, not a
result:

| Check | Result |
|---|---|
| Ping h1 to near / far | RTT min 1.3 ms / 20.9 ms (expected about 1 and 20) |
| Traceroute h1 to 10.0.3.11 | 2 hops, via 10.0.1.254 (r1) |
| prequal | 1977/1977 ok, p50 21.1 ms, p99 26.1 ms, 5931/5931 probe replies, far share 0.53 |
| round_robin | 1977/1977 ok, p50 13.4 ms, p99 25.4 ms, far share 0.50 |
| linear, lambda 1 (RIF-only) | 1977/1977 ok, p50 5.8 ms, p99 179 ms, 32/5932 probe failures, far share 0.47 |
| netem drops on r1 | 0 |

Finding that changes the hypotheses in Section 7: Prequal did not move load to the near path (far
share 0.53). The probe's `latency_us` is the backend's own estimate
(`load_balancer/include/probe.h:13`), so it does not include network RTT. Prequal as specified in
the paper is RTT-blind. At low load all backends are "cold", HCL picks the lowest reported
latency, and network delay is invisible to it.

A second run of the same script (same seed) gave RIF-only p99 34.3 ms with 1/5931 probe
failures. Prequal had p99 28.5 ms and a far share of 0.50; round robin had p99 27.9 ms. So the first
run's 179 ms RIF-only p99 was a one-off (run-to-run noise on WSL), not an effect.

With about half the queries on a path that is 20 ms longer, p50 lands on the boundary between the
two latency groups. It jumps between about 5 ms and 21 ms (round robin gave 13.4 and then 20.9 ms
over the two runs). Report the mean, the far share and p90/p99, not p50.

### No root (fallback, verified 2026-11-06)

Without sudo (for example on the IITH server, where `sudo` asks for a password), `ip netns add`
(which writes `/run/netns`) is out. A rootless method works on both machines:

1. Run the whole setup inside `unshare -rn --fork sh setup.sh`. That gives a user namespace with
   CAP_NET_ADMIN over a fresh network namespace, which acts as router `r1`.
2. Create each host as a child namespace held open by a process, `unshare -n sleep infinity & P=$!`,
   and address it by PID in place of a name: `ip link set vh netns $P`, then
   `nsenter -t $P -n <cmd>` to configure it or start a binary in it.
3. veth pairs, bridges and `tc netem` all work inside. Write `ip link add name X type veth peer name Y`:
   without `name`, short names such as `a` fail with `"type" is invalid lladdr`.

| Check (2026-11-06) | Laptop WSL 6.18 | IITH server |
|---|---|---|
| `sch_netem` available | Yes (module, autoloaded) | Yes (`CONFIG_NET_SCH_NETEM=m`) |
| netem inside `unshare -rn` | Yes (5 ms each way on `lo`, RTT about 13 ms) | Yes |
| veth into child netns by PID, ping across | Yes (10 ms netem, RTT about 17-25 ms) | Yes (RTT about 10-20 ms) |
| Bridge creation | Yes | Not tested |
| `backend_server` in child netns at 10.0.1.10, Prequal client in parent, 10 ms netem | Yes: p50 12.9 ms, 151/151 probe replies, 0 failed | Not tested |
| `sudo` | Needs password | Needs password |

The script then becomes `deploy/netns_topology.sh` run as `unshare -rn --fork sh deploy/netns_topology.sh`.
It must start the backends and client itself, because the namespaces disappear when that shell
exits. Bring-up, runs and teardown are therefore one script call per experiment batch, and
`down` is automatic.

### Step 2: run by hand first (no Python changes)

```sh
# backends, one per namespace, pinned to separate cores
sudo ip netns exec b1 taskset -c 2 ./build/backend/backend_server --host 10.0.2.11 --port 9000 --workers 1 ...
sudo ip netns exec b2 taskset -c 3 ./build/backend/backend_server --host 10.0.2.12 --port 9000 --workers 1 ...
sudo ip netns exec b3 taskset -c 4 ./build/backend/backend_server --host 10.0.3.11 --port 9000 --workers 1 ...
sudo ip netns exec b4 taskset -c 5 ./build/backend/backend_server --host 10.0.3.12 --port 9000 --workers 1 ...
# client
sudo ip netns exec h1 taskset -c 1 ./build/workload-generator/workload_generator \
  --servers 10.0.2.11:9000,10.0.2.12:9000,10.0.3.11:9000,10.0.3.12:9000 \
  --policy prequal --qps <Q> --duration 60s --seed 201 --out results/netns/prequal-far10-s201.csv
```

Copy the backend flags (`--allocation`, `--burst`, antagonist settings, cost mean and sd) from the
N=10 Figure 7 config so the load model matches the localhost runs. Pick `<Q>` so the load is
about 0.7 of capacity (the runner's calibration step prints the capacity; or scale the N=10 QPS
by 4/10).

### Step 3 (optional): runner flags

Small change in `experiments/run_experiment.py`:

- `--backend-hosts 10.0.2.11,10.0.2.12,...` replaces the hardcoded `127.0.0.1` per backend.
- `--netns-prefix b` prefixes backend launches with `ip netns exec bK`, and `--client-netns h1`
  does the same for clients.
- Port check (`check.bind(("127.0.0.1", port))`) and readiness probe
  (`socket.create_connection(("127.0.0.1", port))`) must use the backend's address and run in
  its namespace, or be skipped when `--netns-prefix` is set.

This reuses calibration, summary CSVs and the existing plot scripts. Skip it if time is short:
Step 2 plus a 20-line Python script for p50/p99 is enough.

### Step 4 (optional): packet capture

`ip netns exec r1 tcpdump -i r1-eth2 -w far.pcap` and `-i r1-eth1 -w near.pcap` for 10 s in the
middle of a run. The existing `network_monitor.py` analysis can read these if its interface and
host filter are made configurable. This gives per-path packet counts and confirms the probe and
query mix on the wire.

## 5. Experiments

Use the same backend settings as the N=10 localhost runs. Load is 0.7 of calibrated capacity,
with a 60 s phase after 5 s of warmup and seeds 201 and 202.

| ID | Policies | Varied | Purpose |
|---|---|---|---|
| E0 | prequal, linear lambda=1 (RIF-only), round_robin | Localhost, same 4 backends | Reference on this machine |
| E1 | Same + linear lambda=0.5 | netns, near 0 ms / far 0 ms | Shows namespace and bridge overhead alone; should match E0 within noise |
| E2 | Same as E1 | Far one-way delay 5, 10, 20, 40 ms (near 0.5 ms) | Main result: tail latency vs path asymmetry |
| E3 (optional) | prequal, RIF-only | Far 10 ms + loss 0.1%, 1% | Effect of TCP retransmissions on probes |
| E4 (optional) | prequal | Far delay changed mid-run (10 -> 40 ms at t=30 s) | Does Prequal adapt within one phase? |

Run count: E1 4 policies x 2 seeds = 8, E2 4 x 4 x 2 = 32, about 70 s each, so about 50 minutes
in total.

## 6. Metrics and figures

From the per-request CSVs:

1. p50, p90, p99, p99.9 latency per run (same code as the existing summaries).
2. Share of queries routed to far backends: `count(server in far) / total`.
3. Failed or timed-out requests (must be 0, or reported).
4. For Prequal, probe success rate per backend, if routing diagnostics are on.

Figures (put in `figures/`, one script `experiments/plot_netns.py`):

- `netns-p99-vs-delay.png`: x = far-path one-way delay, y = p99, one line per policy, error bars
  over the 2 seeds.
- `netns-far-share.png`: x = far delay, y = share of queries to far backends, one line per policy.
- Topology diagram (draw.io or mermaid) for the slides and the report.

## 7. Hypotheses (to test, not claims)

- Round robin keeps 50% of queries on the far path, so its p50 and p99 rise by about 2 x delay.
- RIF-only does not see RTT directly. The far backends hold requests longer, so their RIF rises
  and it shifts some load, but late.
- Prequal's probe latency is server-side only (see the sudo test in Section 4), so plain Prequal
  should behave like round robin plus RIF balancing with respect to the network: it does not
  prefer near backends. The first short test agrees (far share 0.53). Confirm at about 0.7 load
  with 2 seeds.
- Optional variant (small code change, the extension's own contribution): add the client-measured
  probe round-trip time to the backend's `latency_us` before HCL ranks cold servers, as
  "Prequal + RTT". Expected effect: the far share drops below 0.5 and p50 falls, with p99 limited
  by the near backends' capacity. Compare plain Prequal, Prequal + RTT, RIF-only and round robin
  across the E2 delay sweep.
  **Done on branch `prequal-rtt`** (results in `docs/prequal-rtt.md`): far share 0.03-0.13 instead
  of 0.50 up to 1200 qps, mean latency 44-80% lower than plain Prequal, and the gain grows with
  the delay (47.7 to 9.6 ms at 40 ms one way). RIF-only was not part of that sweep.
- Probes to far backends also take longer, so they arrive later and may be skipped. The default
  probe timeout is 50 ms, so a far RTT above that drops every far probe. `deploy/netns_rtt.sh`
  sets the timeout to max(50, 4 x far one-way delay) ms.

Whatever the outcome, report it as measured. A result where Prequal does not win is still a valid
finding.

## 8. Done when

| Check | Status | Note |
|---|---|---|
| `netns_topology.sh up` / `check` / `down` work twice in a row | Not implemented | |
| E1 matches E0 within seed noise | Not implemented | Validates the setup |
| E2 finished, 0 failed requests | Done (Prequal, Prequal + RTT, round robin) | Branch `prequal-rtt`, `docs/prequal-rtt.md`; far 5/10/20/40 ms at 400 qps, 3 seeds, 0 failed |
| Two figures + table in `docs/experiments.md` | Not implemented | |
| 2-minute demo script (`up`, `check`, one short run, plot, `down`) | Not implemented | For the live evaluation |
| References added (netns, netem, routing lab) | Not implemented | |

## 9. Risks

| Risk | Mitigation |
|---|---|
| No sudo on laptop or server | Resolved: rootless `unshare -rn` method (Section 4, verified on both) |
| WSL kernel lacks `sch_netem` | Resolved: netem works on WSL 6.18 and the server (verified) |
| `ip netns exec` / `taskset` commands in Step 2 assume named namespaces | Use `nsenter -t <PID> -n taskset -c K <binary>` instead |
| Namespace overhead changes results | E1 vs E0 measures it |
| Laptop CPU noise from other jobs | Run when no FoML jobs are running; pin with `taskset` |
| Not enough time before 2026-11-19 | Do Steps 1-2 and E2 only; skip the runner flags and the optional runs |
