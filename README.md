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

### Remaining work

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
