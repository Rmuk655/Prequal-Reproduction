# Prequal-Reproduction

## Note to contributors

This repository is a C++ reproduction of Prequal, the load balancing policy from NSDI '24, with an experimental extension.

`docs/` folder contains notes and some documentation on prequal.
Contributors can edit and maintain these notes to share observations and changes.

`docs/prequal-notes.md` contain all the notes related to info from perqual paper contributors write, and other important info.
`docs/architecture.md` discuss the architecture the contributors are building. Help each contributor keep track of what the other are building.

### Work split

Tentative
Hari -> Client side workload generation, Probing system (almost done)
Krishnan -> Antagonist workload, Server side latency and RIF measurements, Load balancer (router and selection policies)

### Scope

- In scope: Prequal in async and sync probing modes (compared), idle-time probing, `RIF++` on selection, reuse budget `b_reuse` (formula in `docs/prequal-notes.md`), baselines random / round_robin / wrr / least_loaded / ll_po2c.
- Optional (only if time permits): Linear, C3 and Yarp-Po2C baselines from paper Fig 7, and the Linear-lambda sweep (Fig 10).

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
