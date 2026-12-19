# Prequal-Reproduction

A C++17 reproduction of Prequal, the asynchronous probing load-balancing policy from the NSDI '24 paper ([paper](https://www.usenix.org/system/files/nsdi24-wydrowski.pdf), [slides](https://www.usenix.org/system/files/nsdi24_slides-wydrowski.pdf)), with real client, backend and antagonist-controlled processes talking over TCP, and an experiment runner that regenerates the paper's Figure 6 and Figure 7 plus small-fleet and network-analysis experiments.

## Results

- p99 latency 91% below round-robin (4,668 ms to 426 ms) and 57% below power-of-two-choices (995 ms) at 130% load, mean of 3 seeds with N=9 backends, measured in real-process runs (client, backend and antagonist processes over TCP); per-seed numbers in `results/sched/`.
- Two choices cut mean p99 by 39-74% versus one; more choices help little (`docs/experiments.md`).

## What it does

- Each client process owns its load balancer and a private asynchronous probe pool (max 16 probes, reuse budget, RIF++ on reuse, hot-cold lexicographic selection).
- Policies: `random`, `round_robin`, `wrr`, `least_loaded`, `ll_po2c`, `prequal`; Figure 7 also compares YARP and C3 (`docs/experiments.md`).
- Backends answer probes independently of the CPU work queue; the antagonist is a capacity controller inside the backend, not a separate executable.
- An open-loop Poisson workload generator with ramp schedules measures latency from the scheduled arrival time.
- `experiments/` spawns the fleet from a YAML config, runs it, and `metrics/analysis.py` produces the figures.

## Architecture

```mermaid
flowchart LR
    CFG["experiments/run_experiment.py<br/>+ YAML config"] --> WG
    subgraph Client process
        WG["open-loop Poisson<br/>workload generator"] --> R["router + policy"]
        R --- PP["async probe pool<br/>(max 16, HCL selection)"]
    end
    R -- "work channel (TCP)" --> WH
    PP -- "probe channel (TCP)" --> PH
    subgraph Backend process
        WH["work handler"] --- RIF["RIF tracker"]
        PH["probe handler"] --- RIF
        AC["antagonist<br/>capacity controller"] --- WH
    end
    WG --> CSV["client-*.csv"] --> AN["metrics/analysis.py<br/>percentiles, figures"]
```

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
| `docs/` | `design.md`, `architecture.md`, `experiments.md`, `protocol.md`, `prequal-notes.md` |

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

## Experiments and evidence

All numbers below come from `docs/experiments.md` and `docs/stats/runs.csv`.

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

RIF tracker probe path: `probe()` now copies the nearest bucket's latencies under the lock and finds the median outside it with `std::nth_element` (O(n)) instead of sorting under the lock, so `admit()`/`complete()` no longer wait behind a sort. With a full 4096-sample window, 4 worker threads and one thread probing in a loop (`build/backend/bench_rif_tracker 4 3 [single]`, median of 3 runs), admit+complete throughput rose from 79,362 to 856,328 ops/s (mixed RIF buckets) and from 82,017 to 2,787,003 ops/s (one bucket); probes/s rose from 30,286 to 64,722 and from 10,215 to 38,873.

## Scheduler profiling with eBPF

`scripts/sched_profile.bt` (bpftrace, raw `sched_switch`/`sched_wakeup` tracepoints with BTF casts, so no kernel headers are needed) traces every `backend_server` thread and records:

- run-queue latency: time from becoming runnable (wakeup or preemption) until the thread gets a CPU;
- off-CPU time: time from being switched out, for any reason, until switched in again (includes idle blocking);
- on-CPU and run-queue time per backend process, to show how evenly a policy spreads work.

`scripts/sched_profile.sh` runs one real-process trial (calibrated Figure 7 settings, N=9 backends, 130% load), attaches the trace when the measured trial starts (after calibration), and writes `results/sched/<policy>[-<tag>].txt` (percentiles, totals, log2 histograms and the run's request latency, summarised by `scripts/sched_summary.py`); raw traces and run output are deleted.

```sh
# as root (bpftrace needs it); the experiment itself runs as RUN_AS
for s in 201 202 203; do for p in prequal round_robin ll_po2c; do
  sudo RUN_AS=$USER bash scripts/sched_profile.sh $p s$s --repeat-seeds $s
done; done
```

Measured on WSL2 (kernel 6.18, bpftrace 0.20.2) with seeds 201-203, one run per seed and policy (9 runs); each cell is the range over the three seeds. Other jobs shared the machine during the runs.

| Policy | Request p99 (ms) | Run-queue p50 (µs) | Run-queue p99 (µs) | Total off-CPU (s) | Total run-queue wait (s) | CV of on-CPU time across backends |
|---|---|---|---|---|---|---|
| Prequal | 357-512 | 9.4-9.7 | 229-261 | 9,991-10,140 | 59.7-66.1 | 0.116-0.170 |
| Power-of-two (`ll_po2c`) | 610-1,692 | 9.0-9.5 | 217-231 | 6,910-7,125 | 51.5-56.5 | 0.094-0.125 |
| Round-robin | 3,798-5,327 | 9.4-22.4 | 228-273 | 7,038-7,191 | 56.7-68.2 | 0.009-0.013 |

Kernel run-queue latency is about the same under all three policies (p50 near 9-10 µs, p99 near 220-270 µs; one round-robin run had p50 22 µs), so the 10x gap in request p99 does not come from backend threads waiting for a CPU. The difference shows in where the work goes: round-robin gives every backend almost the same CPU time (CV about 0.01) even while the antagonist cuts some backends' capacity, so requests queue inside those backends, while Prequal and power-of-two spread CPU time unevenly (CV 0.09-0.17), consistent with steering requests away from constrained backends. Total off-CPU time is dominated by idle threads blocking for work, so it tracks thread count and run length rather than contention; Prequal's higher figure is not extra CPU waiting.

## Limitations and future work

- The paper's time-based and record-insert stale-RIF strategies (Figure 4) are not implemented.
- A staged parameter sweep (726 trials) did not reproduce the paper's ranking in fresh-seed confirmations, so its selected profiles are not claimed as a reproduction (`docs/experiments.md`).
- N=100 runs share cores through quotas rather than using exclusive cores.
- Planned extensions: error aversion against sinkhole replicas, synchronous probing, an adaptive probe timeout under delay and loss, Docker deployment, and routed multi-hop deployment (`docs/extension-routed-deployment.md`, `docs/demo-and-extensions.md`).
- Network-realism smoke test: `sudo bash deploy/netns_test.sh`.

## Contributors

Hari: client side (load balancer, probing, workload generator). Krishnan: server side (backend, antagonist capacity controller, server-side measurements, small-fleet runs).
