# Prequal-Reproduction

The runnable real-process Figure 6/7 setup and commands are documented in
[`docs/experiments.md`](docs/experiments.md). Each client has its own load
balancer and probe pool. Each backend handles probes separately from work and
contains its antagonist capacity controller; there is no antagonist executable.
The older work split and architecture sketch below describe the initial plan.

## Note to contributors

This repository is a C++ reproduction of Prequal, the load balancing policy from NSDI '24, with an experimental extension.

`docs/` folder contains notes and some documentation on prequal.
Contributors can edit and maintain these notes to share observations and changes.

`docs/prequal-notes.md` contain all the notes related to info from perqual paper contributors write, and other important info.
`docs/architecture.md` discuss the architecture the contributors are building. Help each contributor keep track of what the other are building.

### Work split

#### Hari — client side (load balancer, probing, workload generation)

Done so far:
- **Common library (`common/`)**
  - `clock.h`: clock utilities and `time_it` helper (now on `steady_clock`, so timings never jump with wall-clock changes).
  - `transport.h` / `transport_tcp.cpp`: pluggable transport interface with a TCP implementation, including `connect_timeout` (non-blocking connect, cancellable).
  - `wire.h` / `wire.cpp`: binary wire protocol (QUERY, PROBE, HEALTH and their responses), documented in `docs/protocol.md`.
  - `config.h` / `config.cpp`: `key = value` config files + `--key=value` CLI overrides, endpoint list parsing.
- **Load balancer library (`load_balancer/`, target `lb_core`)**
  - `server_state`: client-local per-server RIF, EWMA latency, success/error counts, health with cooldown.
  - `probe_pool`: Prequal probe pool — max size 16, staleness limit, `b_reuse` budget from the paper, RIF++ on reuse, alternating oldest/worst removal at rate `r_remove`.
  - `candidate_selection`: hot-cold lexicographic (HCL) selection, RIF quantile, worst-probe ranking.
  - `probe_manager`: async background probing (`r_probe` per query, targets sampled without replacement, idle probing, per-probe timeouts, reconnect with backoff).
  - `router`: ties policy, server state and probing together; `route()` never blocks on the network.
  - Policies: `random`, `round_robin`, `wrr` (weights from client-observed success rate / latency), `least_loaded`, `ll_po2c`, `prequal`.
- **Workload generator (`workload-generator/`, target `wg_core` + `workload_generator` binary)**
  - Open-loop Poisson arrivals with ramp schedules (e.g. `"10s:100,20s:100-400"`), latency measured from scheduled arrival.
  - Query cost ~ truncated N(mean, sd).
  - Pipelined per-server connections, request timeouts, per-request CSV output and summary (mean, p50/p90/p99/p99.9, achieved QPS, probe count).
- **Build and tests**
  - CMake for `common`, `load_balancer`, `workload-generator` and `tests`.
  - Header-only test harness (`tests/unit/test_harness.h`) and an in-process fake backend (`tests/support/`).
  - Unit tests for wire, config, transport, candidate selection, probe pool, reuse budget, server state, all policies, probe manager, Prequal steering, cost distribution, ramp schedule and the generator end to end, plus CLI tests. Run with `ctest --test-dir build`.

#### Krishnan — server side (backend replicas, antagonist)

- **Backend replica (`backend/`)**
  - Server speaking the wire protocol in `common/include/wire.h` (see `docs/protocol.md`).
  - Work handler: CPU-bound hash loop whose duration scales with the query's `cost`.
  - Probe handler: replies with current RIF and the latency estimate.
  - Health handler.
  - `rif_tracker`: RIF counter, and per-query records of (latency, RIF at arrival) used to report the median latency of recent queries near the current RIF.
  - `tests/unit/test_latency_estimator.cpp`: unit tests for the latency-by-RIF estimator (left empty for you; the tests CMake picks it up once it includes `test_harness.h`).
- **Antagonist workload (`antagonist/`)**
  - CPU burner pinned to the same core(s) as selected backends.
  - Varying duty-cycle patterns (constant, periodic, random bursts) to create heterogeneous, time-varying server capacity.
- **Server-side measurements**
  - Backend RIF and CPU utilisation sampling, written to `results/` for analysis.

### Remaining work (current, 2026-11-05)

Course rules (`ProjectOrientation.pdf`): a networked-software project, where a reproduction of a good paper is accepted. A References section is required. Grading covers the problem statement (originality, challenge), system design, module implementation, end-to-end integration, performance evaluation and presentation. Final evaluation is a live presentation and demo, with near-real-world deployment expected. Target: the "Very High" column, which needs an original, technically sound extension on top of the reproduction.

| Item | Status | Note |
|---|---|---|
| Backend, antagonist, metrics, experiment runner | Done | The antagonist is a capacity controller inside the backend. See `docs/experiments.md`. |
| Figure 6 and Figure 7 reproduction | Done | N=100 on shared cores, plus small fleets: Figure 6 at N=9 and N=10, Figure 7 at N=9 and N=10. Plots are in `figures/`. |
| Small-fleet sensitivity runs (pool size, probe rate, Q_RIF, max probe age) | Done | Ran on the IITH AI server. See `docs/experiments.md`, section "Small-fleet runs on the IITH AI server". |
| Network analysis (packet-capture charts) | Done | In `figures/network-analysis/`. |
| Extension (Hari) | Optional, plan ready | Routed multi-hop deployment with per-path `netem` delay; Prequal probes are blind to network RTT, optional "Prequal + RTT" variant. Plan: `docs/extension-routed-deployment.md`. |
| Docker deployment (Hari) | Not started | `docker/` files are empty. See below. |
| Adaptive probe timeout under delay and loss (Hari) | Not started | Own change that fixes what breaks under netem. See below. |
| Network realism (Hari) | Optional, smoke test passes | `sudo bash deploy/netns_test.sh`: client, router and 4 backends in network namespaces with near/far `netem` delay, 0 failed requests. Full runs (E1, E2) not done. |
| Prequal + RTT (branch `prequal-rtt`) | Done | `--probe-add-rtt 1` adds the client-measured probe RTT to the backend's latency before HCL ranks cold servers. Rootless test `unshare -rn --fork bash deploy/netns_rtt.sh`: far share 0.03-0.13 instead of 0.50, mean latency 44-80% lower than plain Prequal. See `docs/prequal-rtt.md`. |
| References section | Done | At the end of `docs/design.md` (Prequal NSDI'24, Power of Two Choices, C3). Add it to the report and slides too. |
| System design material (block diagram, pseudocode, flow chart) | Done | `docs/design.md`: probe pool, HCL selection, async probing, request path, References. |
| Live demo and presentation | To do | Final evaluation is a live presentation and demo. |

### Beyond the paper

Checked against the NSDI'24 paper, including Appendix A (arXiv v1): the paper covers the nine policies, probe rate (Fig 8), RIF quantile (Fig 9), pool size 16, error aversion, synchronous mode and the Linear rule sweep (Fig 10, Appendix A). These are reproduction. Not in the paper:

| Item | Where |
|---|---|
| Small fleets (N=6, 9, 10, 12) against the paper's 100 replicas | `figures/`, `docs/experiments.md` |
| LL-Po(d)C for d = 1 to 10, YARP at several probe rates | `--policies` in `experiments/run_experiment.py` |
| Stale-information sweep, max-probe-age sweep | `experiments/stale_info_sweep.py`, server runs |
| Packet-capture network analysis | `figures/network-analysis/` |
| Planned: emulated delay, loss, bandwidth (netem) and an adaptive probe timeout | Hari sections below |

Appendix A reproduction: the Linear lambda sweep was run with 13 lambda values on a 10-server fleet (5 slow at 2x, 94% load, three seeds); results and figure in `docs/experiments.md` and `figures/linear-lambda-sweep.png`.

#### Hari: extension

Implement error aversion in `load_balancer/` so a replica that fails fast but reports low load (a sinkhole) is avoided. Optionally add the synchronous probing mode for an async versus sync comparison. The design is in `docs/plan.md` section 5. Deliverables: the implementation, unit tests, an experiment where some backends fail fast, and a figure comparing Prequal with and without the extension.

#### Hari: deployment

Fill in `docker/Dockerfile.backend`, `docker/Dockerfile.load-balancer` and `docker/docker-compose.yml`: N backends and the clients on one bridge network, a mounted `results/` volume, and a single command that runs a small Figure 6 or 7 sweep. Other places to deploy, from simplest to most realistic:

- Linux network namespaces or Mininet on one host, with no Docker needed (needs root).
- Several VMs (VirtualBox, Multipass or QEMU) on one machine.
- Free-tier cloud VMs in different regions, which give real wide-area latency and are the strongest case for the deployment bonus.
- The GitHub Actions hosted runner, already used in `.github/workflows/prequal-100x100.yml`.

#### Live demo (short runs, no 12-hour sweep)

The full Figure 6/7 runs take 30-40 minutes at N=9/10 and hours at N=100, so the demo uses short runs. Show the measured numbers from `figures/` for the full runs. Commands (from the repo root, venv active, `MPLBACKEND=Agg`):

```sh
# 1. About 15 s: layout check on a 4-server smoke config.
python -m experiments.run_experiment --config experiments/configs/baseline.yaml --out results/demo-smoke

# 2. About 2 min each: Prequal alone at N=9, one repeat, one load level set (no plot).
python -m experiments.run_experiment --config experiments/configs/selection_rules_calibrated.yaml \
  --servers 9 --policies prequal --repeats 1 --repeat-seeds 201 --no-plot --out results/demo-prequal
# Same with a baseline policy for comparison: change `--policies prequal` to `--policies wrr` (or random, round_robin).
```

Rehearse these before the evaluation and keep the output folders ready in case the live run fails.

#### Hari: network realism (re-run under realistic networks)

Goal: repeat a short run with delay, loss and a bandwidth limit between clients and backends, and compare against the localhost baseline. Every run uses `127.0.0.1` (backend ports from 19000), so emulating the network on the loopback device `lo` needs no code change and no Docker.

```sh
# Needs root (sudo) and the netem kernel module. Test that this command succeeds first.
sudo tc qdisc add dev lo root netem delay 10ms loss 0.1% rate 100mbit
# Run the same short job as the demo (Prequal and one baseline policy), writing to a new folder per setting.
python -m experiments.run_experiment --config experiments/configs/selection_rules_calibrated.yaml \
  --servers 9 --policies prequal wrr --repeats 1 --repeat-seeds 201 --no-plot --out results/net-d10-l0.1
# ALWAYS remove the emulation afterwards; it affects all localhost traffic.
sudo tc qdisc del dev lo root
```

Settings to run: delay 1, 10 and 50 ms (each packet is delayed once per direction, so the round trip is twice that), loss 0, 0.1% and 1%, and one rate limit (for example `rate 10mbit`), plus the plain localhost baseline. Probes use a 200 ms timeout and requests a 5 s timeout, so record the probe timeout counts, p99 latency and error rate from `summary.csv`. Deliverables: the results, a figure (p99 against delay and loss, Prequal against the baseline), and a section in `docs/experiments.md` with the exact commands used.

Not yet tested: WSL2 kernels often lack the `sch_netem` module. If the `tc` command fails, run it on a Linux VM (VirtualBox, Multipass) or use Linux network namespaces with veth pairs. The IITH AI server has no root, so it cannot apply netem.

#### Hari: adaptive probe timeout (own extension, after the netem runs)

Probes use a fixed 50 ms timeout (`probe_timeout_ms`). With 50 ms one-way delay or 1% loss most probes should time out, so the pool empties and Prequal falls back to random picks. Fix and test:

1. Config-only variant (no code): set `probe_timeout_ms` to about 2x the one-way delay plus 20 ms for each netem setting, and compare against the default.
2. Adaptive variant: in `load_balancer/src/probe_manager.cpp` keep a per-server EWMA of probe round-trip time and use `max(50 ms, 3 x EWMA)` as that server's timeout, capped at about 500 ms. Add a config key (for example `probe_timeout_adaptive`, default false) so one binary runs both.
3. Report p99, error rate, probe timeout count and pool size for default, config-only and adaptive timeouts at each netem setting. Details and steps: `docs/demo-and-extensions.md`, section 2, step 6.

#### Original remaining work (initial plan, superseded)

- **Backend and antagonist**: everything under Krishnan above (both directories are still empty placeholders).
- **Metrics (`metrics/`)**: `recorder.h` / `collector.cpp` to gather client CSVs and backend samples; `analysis.py` for latency percentiles, error rate, throughput, probe overhead and RIF/CPU distributions, plus plots.
- **Experiments (`experiments/`)**: `run_experiment.py` to spawn backends, antagonists and the client from a config, and fill in the YAML configs (baseline, antagonist load, heterogeneous servers, load ramp — paper Fig 6, probe rate — Fig 8, RIF quantile — Fig 9). Document them in `docs/experiments.md`.
- **Prequal extensions**: error aversion to avoid sinkholing (a server that fails fast but reports low load), and optionally the synchronous probing mode for an async vs sync comparison.
- **Integration**: end-to-end run of the workload generator against real backends with antagonists; tune defaults (`q_rif`, `r_probe`, `r_remove`, pool size).
- **Docker (optional)**: Dockerfiles and `docker-compose.yml` for multi-host runs.

## High-Level Architecture (AI)
```text
                    ┌──────────────────────────────────────┐
                    │         Experiment Controller        │
                    │  run_experiment.py + configs/*.yaml  │
                    └──────────────────┬───────────────────┘
                                       │ spawns + configures client,
                                       │ backends and antagonists
                                       ▼
   CLIENT PROCESS  (workload-generator binary, links the LB library)
┌──────────────────────────────────────────────────────────────────┐
│ ┌───────────────────────┐            ┌─────────────────────────┐ │
│ │   Workload Generator  │  latency,  │        Recorder         │ │
│ │ • Poisson arrivals    │  status    │ • per-request latency   │ │
│ │ • ramp schedule       │───────────►│ • errors / timeouts     │ │
│ │ • cost ~ N(mean, sd)  │            │ • probe counts          │ │
│ └───────────┬───────────┘            └─────────────────────────┘ │
│             │ route() per query                                  │
│             ▼                                                    │
│ ┌──────────────────────────────────────────────────────────────┐ │
│ │ Router                                                       │ │
│ │                                                              │ │
│ │ Policy: random | round_robin | wrr | least_loaded |          │ │
│ │         ll_po2c | PREQUAL (hot-cold lexicographic rule)      │ │
│ │                                                              │ │
│ │ ┌──────────────┐ ┌───────────────┐ ┌────────────────────┐    │ │
│ │ │ Server State │ │  Probe Pool   │ │   Probe Manager    │    │ │
│ │ │ client-local │ │ max 16 probes │ │ async + sync probes│    │ │
│ │ │ RIF, health  │ │ reuse, expire │ │ random targets,    │    │ │
│ │ └──────────────┘ └───────────────┘ └────────────────────┘    │ │
│ │                                                              │ │
│ │ async: select() reads the pool, never waits on the network;  │ │
│ │ sync: probes sent per query, select on d-1 replies/timeout   │ │
│ └──────────────────────────────────────────────────────────────┘ │
└───────────────────────┬─────────────────────────┬────────────────┘
                        │ work channel            │ probe channel
                        │ queries ▼  responses ▲  │ probes ▼  replies ▲
          Pluggable transport (common/transport.h): tcp | ...
                        │                         │
        ┌───────────────┴───────────┬─────────────┴────────────┐
        ▼                           ▼                          ▼
 ┌──────────────┐           ┌──────────────┐           ┌──────────────┐
 │  Backend S1  │           │  Backend S2  │           │  Backend S3  │
 │              │           │              │           │              │
 │ • work       │           │ • work       │           │ • work       │
 │   (hash loop)│           │   (hash loop)│           │   (hash loop)│
 │ • probe      │           │ • probe      │           │ • probe      │
 │ • health     │           │ • health     │           │ • health     │
 │ • RIF tracker│           │ • RIF tracker│           │ • RIF tracker│
 └──────▲───────┘           └──────────────┘           └──────▲───────┘
        │ same core                (no antagonist)             │ same core
 ┌──────┴──────┐                                       ┌──────┴──────┐
 │ Antagonist  │                                       │ Antagonist  │
 │ CPU burner, │                                       │ CPU burner, │
 │ varying duty│                                       │ varying duty│
 └─────────────┘                                       └─────────────┘

                    ┌─────────────────────────────────┐
                    │        Metrics Collection       │
                    │                                 │
                    │ Recorder output + backend RIF / │
                    │ CPU samples ──► results/ ──►    │
                    │ metrics/analysis.py             │
                    │                                 │
                    │ • Mean latency, p50/p90/p99     │
                    │ • Errors, throughput            │
                    │ • Probe overhead                │
                    │ • RIF / CPU distributions       │
                    └─────────────────────────────────┘
```

## Project Structure (AI)

All files below exist as empty placeholders; we fill them in as we build each component.
C++17 + CMake for the system, Python for experiment orchestration and analysis.

```text
mini_prequal/
├── README.md
├── LICENSE
├── CMakeLists.txt
├── .gitignore
│
├── common/                    # shared by every binary
│   ├── CMakeLists.txt
│   ├── include/
│   │   ├── wire.h             # message types / frame layout
│   │   ├── transport.h        # pluggable transport interface (swap protocols per experiment)
│   │   ├── clock.h
│   │   └── config.h
│   └── src/
│       ├── transport_tcp.cpp
│       └── config.cpp
│
├── backend/                   # server replica
│   ├── CMakeLists.txt
│   ├── include/
│   │   ├── rif_tracker.h      # RIF counter + latency-by-RIF estimator
│   │   └── work.h             # CPU-bound hash-loop query
│   └── src/
│       ├── main.cpp
│       ├── rif_tracker.cpp
│       ├── work.cpp
│       └── handlers/
│           ├── work.cpp
│           ├── probe.cpp
│           └── health.cpp
│
├── load-balancer/             # client-side LB library
│   ├── CMakeLists.txt
│   ├── include/
│   │   ├── router.h
│   │   ├── policy.h           # interface every selection rule implements
│   │   ├── candidate_selection.h
│   │   ├── server_state.h
│   │   ├── probe_pool.h
│   │   └── probe_manager.h
│   └── src/
│       ├── router.cpp
│       ├── candidate_selection.cpp
│       ├── server_state.cpp
│       ├── probe_pool.cpp
│       ├── probe_manager.cpp
│       └── policies/
│           ├── random.cpp
│           ├── round_robin.cpp
│           ├── wrr.cpp
│           ├── least_loaded.cpp
│           ├── ll_po2c.cpp
│           └── prequal.cpp
│
├── workload-generator/        # open-loop client; links the LB library
│   ├── CMakeLists.txt
│   ├── include/
│   │   ├── generator.h
│   │   ├── cost_distribution.h
│   │   └── ramp_schedule.h
│   └── src/
│       ├── main.cpp
│       ├── generator.cpp
│       ├── cost_distribution.cpp
│       └── ramp_schedule.cpp
│
├── antagonist/                # CPU contention on selected backend cores
│   ├── CMakeLists.txt
│   └── src/
│       ├── main.cpp
│       ├── cpu_load.cpp
│       └── workload_patterns.cpp
│
├── metrics/
│   ├── CMakeLists.txt
│   ├── include/
│   │   └── recorder.h
│   ├── src/
│   │   └── collector.cpp
│   └── analysis.py
│
├── experiments/
│   ├── configs/
│   │   ├── baseline.yaml
│   │   ├── antagonist_load.yaml
│   │   ├── heterogeneous_servers.yaml
│   │   ├── load_ramp.yaml     # paper Fig 6
│   │   ├── probe_rate.yaml    # paper Fig 8
│   │   └── rif_quantile.yaml  # paper Fig 9
│   └── run_experiment.py
│
├── tests/
│   ├── CMakeLists.txt
│   └── unit/
│       ├── test_probe_pool.cpp
│       ├── test_reuse_budget.cpp
│       └── test_latency_estimator.cpp
│
├── docker/                    # optional
│   ├── Dockerfile.backend
│   ├── Dockerfile.load-balancer
│   └── docker-compose.yml
│
├── docs/
│   ├── architecture.md
│   ├── prequal-notes.md
│   ├── protocol.md
│   ├── experiments.md
│   └── paper/                 # NSDI'24 Prequal paper + slides
│
└── results/
    └── .gitkeep
```
