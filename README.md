# Prequal-Reproduction

A C++17 reproduction of Prequal, the asynchronous probing load-balancing policy from the NSDI '24 paper (paper and slides in `docs/paper/`), with real client, backend and antagonist-controlled processes talking over TCP, and an experiment runner that regenerates the paper's Figure 6 and Figure 7 plus small-fleet and network-analysis experiments.

## Results

- p99 latency 88% below round-robin (1,603 ms to 196 ms) and 64% below power-of-two-choices at 130% load, measured in real-process runs (client, backend and antagonist processes over TCP).
- Two choices cut mean p99 by 39-74% versus one; more choices help little (`docs/experiments.md`).

## What it does

- Each client process owns its load balancer and a private asynchronous probe pool (max 16 probes, reuse budget, RIF++ on reuse, hot-cold lexicographic selection).
- Policies: `random`, `round_robin`, `wrr`, `least_loaded`, `ll_po2c`, `prequal`; Figure 7 also compares YARP and C3 (`docs/experiments.md`).
- Backends answer probes independently of the CPU work queue; the antagonist is a capacity controller inside the backend, not a separate executable.
- An open-loop Poisson workload generator with ramp schedules measures latency from the scheduled arrival time.
- `experiments/` spawns the fleet from a YAML config, runs it, and `metrics/analysis.py` produces the figures.

## Layout

| Path | Contents |
|---|---|
| `common/` | clock, pluggable transport (TCP), binary wire protocol (`docs/protocol.md`), config parsing |
| `load_balancer/` | server state, probe pool, candidate selection, probe manager, router, policies |
| `workload-generator/` | `workload_generator` binary and `wg_core` library |
| `backend/` | `backend_server`: work, probe and health handlers, RIF tracker |
| `antagonist/`, `metrics/` | antagonist workload patterns; analysis and plotting (`metrics/analysis.py`) |
| `experiments/` | `run_experiment.py`, configs in `experiments/configs/`, scaling, sweeps, plotting |
| `deploy/` | network-namespace scripts (`netns_test.sh`, `netns_crosstraffic.sh`) |
| `tests/` | C++ unit tests (`ctest`) and Python tests (`tests/test_*.py`) |
| `figures/`, `docs/stats/` | generated plots and run statistics |
| `docs/` | `design.md`, `architecture.md`, `experiments.md`, `protocol.md`, `prequal-notes.md`, `slides/presentation.md` |

## Build and run

Commands as documented in `docs/experiments.md`:

```sh
cmake -S . -B build -DCMAKE_BUILD_TYPE=RelWithDebInfo && cmake --build build -j4
ctest --test-dir build --output-on-failure
python -m pip install -r experiments/requirements.txt
python -m unittest discover -s tests -p 'test_*.py'

# One run from a config (output directory must not exist):
python experiments/run_experiment.py --config experiments/configs/load_ramp.yaml --out results/figure6
python experiments/run_experiment.py --config experiments/configs/selection_rules.yaml --out results/figure7
python experiments/run_experiment.py --config experiments/configs/selection_rules_calibrated.yaml \
  --servers 9 --out results/figure7-n9
```

CMake 3.28 or newer is required (`CMakeLists.txt`). The paper-scale N=100 batch is described in `docs/experiments.md`.

## Results

All numbers below come from `docs/experiments.md`, `docs/stats/runs.csv` and `docs/slides/presentation.md`.

| Experiment | Where | Note |
|---|---|---|
| Figure 6 (load ramp), N=100, seeds 301-303 | `figures/fig6-load-ramp-n100-s301-303.png` | 6,991,112 requests in 8.6 h |
| Figure 7 (nine selection rules), N=100, seeds 301-303 | `figures/fig7-selection-rules-n100-s301-303.png` | 8,069,445 requests in 8.1 h |
| Figures 6 and 7, small fleets N=9 and N=10 | `figures/*-small-fleet.png` | run on the IITH AI server |
| Linear lambda sweep (paper Appendix A), 10 servers | `figures/linear-lambda-sweep.png` | mixing latency and RIF at lambda=0.5 stays 13-25% below RIF-only in the tested variants |
| LL vs LL-Po2C by client count | `docs/experiments.md` | LL piles traffic on two servers (31% at 10 clients, 72% at 100); Po2C stays near 10% each |
| Local power-of-d | `docs/experiments.md` | two choices cut mean p99 by 39-74% versus one; more choices help little |
| Packet-capture network analysis | `figures/network-analysis/` | |

N=100 runs pack about 13 backends per core under cgroup CPU quotas and scale all timers by a calibrated factor; see "Shared cores with CPU quotas" and "Time scaling and calibration" in `docs/experiments.md`.

## Limitations and future work

- The paper's time-based and record-insert stale-RIF strategies (Figure 4) are not implemented.
- A staged parameter sweep (726 trials) did not reproduce the paper's ranking in fresh-seed confirmations, so its selected profiles are not claimed as a reproduction (`docs/experiments.md`).
- N=100 runs share cores through quotas rather than using exclusive cores.
- Planned extensions: error aversion against sinkhole replicas, synchronous probing, an adaptive probe timeout under delay and loss, Docker deployment, and routed multi-hop deployment (`docs/extension-routed-deployment.md`, `docs/demo-and-extensions.md`).
- Network-realism smoke test: `sudo bash deploy/netns_test.sh`.

## Contributors

Hari: client side (load balancer, probing, workload generator). Krishnan: server side (backend, antagonist capacity controller, server-side measurements, small-fleet runs).

## Architecture sketch

```text
 experiments/run_experiment.py + configs  -> spawns clients and backends
 CLIENT: workload generator -> router (policy, server state, probe pool, probe manager)
            | work channel (queries)        | probe channel (probes)
            v                               v
 BACKENDS: work handler (hash loop) | probe handler | health | RIF tracker | antagonist capacity controller
 results/ -> metrics/analysis.py -> latency percentiles, errors, throughput, probe overhead
```
