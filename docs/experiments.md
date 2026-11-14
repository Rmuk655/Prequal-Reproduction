# Experiments

Each client process owns its load balancer and a private asynchronous probe pool. Queries go over
persistent TCP connections to backend processes; backend readers answer probes independently of the
CPU work queue. The antagonist is a CPU-availability controller embedded in the backend, not a separate
executable. The full earlier write-up of every run is recoverable with
`git show 1d657c7:docs/experiments.md`.

## Build and run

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

`--servers N` resizes a run; clients default to N and the probe pool to `max(4, floor(0.16*N))` (16 at
N=100). Probes per query are `min(3, N)`. Each run keeps its commands, seeds, calibration, per-request
CSVs, backend CPU samples and logs; a failed trial fails the whole experiment.

### Paper-scale batch (N=100, shared cores)

```sh
bash experiments/setup_network_monitor.sh        # one time: restricted tcpdump copy with cap_net_raw
MPLBACKEND=Agg OPENBLAS_NUM_THREADS=1 python -u -m experiments.reproduce_scaled \
  --servers 100 --clients 100 --server-cores 8 --workers 1 --capture-seconds 10 \
  --client-exit-grace-seconds 900 --keep-raw --seeds 201 202 203 --out ~/prequal-results/run-100
```

This runs Figure 6 (three load ramps, one per seed) and then Figure 7 (nine policies at 70% and 90%,
per seed: 54 trials), one at a time, and finishes with the offline network analysis. Time per N=100
batch: about 16 h.

## Shared cores with CPU quotas

A 100-backend fleet does not fit on the laptop's cores, so backends are packed about 13 per core
(`--auto-fit`, `--server-cores B`): one core is reserved for clients and one for other work. Each
backend runs in its own transient user systemd service with a cgroup v2 `CPUQuota` of `100/K %`
(K = backends per core, rounded down), pinned to one logical CPU. The quota caps all backend threads,
including probe handling. Requirements: a user systemd manager with the CPU controller delegated; the
runner checks the quota and affinity of every backend and fails instead of running unbounded. It never
uses sudo. The IITH AI server has cgroup v1 only, so N=100 runs on the laptop (WSL2) and the small-fleet
runs on the server. Quotas do not give exclusive cores: other processes can still share them.

## Time scaling and calibration

Calibration measures nominal QPS and the Linear alpha. Every timer (probe expiry, probe timeouts, YARP
cache validity, WRR report validity, request deadlines, antagonist ON/OFF, phase/warmup durations) is
stretched by one factor so a backend with a smaller CPU share behaves like a full-speed one:
`(paper_qps_per_server) / (calibrated_qps_per_server)`, with the paper's 5600 QPS at 75% load over 100
servers as the anchor. CPU quotas, work cost, pool size, probes per query and antagonist severity do not
change. Factors used: about 17x (Fig 6, N=100), 18.6x (Fig 7, N=100), 1.1x (N=9/10). All reported
latencies are in reference time (wall time / factor); a request slower than the 5 s reference deadline
counts as a failure and is charged the deadline in the percentiles. Warmup is excluded.

WRR and YARP telemetry (`--wrr-report-ms 0`, `--yarp-poll-ms 0`) is budget-matched to Prequal: the
polling interval is derived from `r_probe*q + q/(exp(q*t)-1)` at the offered rate, so all policies spend
about the same number of report messages.

## Figures

| Figure | What it shows | Files |
|---|---|---|
| Fig 6 | Load ramp, Prequal vs WRR: mean of per-seed window percentiles, min-max shading | `figures/fig6-load-ramp-n100-s301-303.png`, `...-n10-small-fleet.png`, `...-n9-small-fleet.png` |
| Fig 7 | Nine selection rules at 70% and 90%: dark/light bars are mean per-seed p90/p99; dots and whiskers are per-seed p99 and their min-max; a `>` label marks a bar cut by the axis | `figures/fig7-selection-rules-n100-s301-303.png` (500 ms axis), `...-n10-small-fleet.png`, `...-n9-small-fleet.png` |

Redraw from saved summaries, without raw data or a new run (`--figure7-max-ms` sets the Figure 7 axis;
`--smooth-windows K` averages K consecutive windows in Figure 6):

```sh
MPLBACKEND=Agg python -m metrics.analysis --from-summaries RUN/manifest.json \
  --figure7-max-ms 5000 --smooth-windows 5 --out RUN/redraw
```

## Network analysis

The capture is external to the system under test: a restricted `tcpdump` copy (`cap_net_raw`) samples
loopback for 10 s or 100,000 packets at 70% load, at a random position in the middle half of the
post-warmup window. After both figures finish, TShark with `metrics/prequal_rpc.lua` decodes QUERY,
PROBE and TELEMETRY RPCs and `experiments/analyze_network.py` writes per-second RPC counts, per-backend
routing and pool diagnostics to `figures/network-analysis/` (`*-network.png` from packets,
`*-diagnostics.png` from packets plus client logs). Monitoring has nonzero overhead, so these runs are
labelled diagnostic.

```sh
# Decode one saved capture:
python -m experiments.analyze_network --capture RUN/.../network-prequal-0.plan.capture.json --out results/wireshark-demo/prequal
# Live 100-backend demo, Prequal then WRR, with antagonist overlay (about 20 min; --dry-run to inspect):
python -u -m experiments.live_antagonist_demo --out results/live-antagonist-demo
```

Measured at N=100: PROBE/QUERY = 3.00-3.01 (`r_probe = 3`); WRR/YARP telemetry arrives as bursts of
100 x 100 reports per round.

## Small-fleet runs on the IITH AI server

Run on 2026-11-05 with `experiments.run_experiment`, one run at a time, nice 10. Prequal-only sensitivity
runs take about 107 s each; all runs exited 0.

| Run | Config | Duration | Output |
|---|---|---|---|
| Fig 6, N=10 / N=9 | `load_ramp.yaml` | 1881 s / 1887 s | `figures/fig6-load-ramp-n10-small-fleet.*`, `...-n9-...` |
| Fig 7, N=9 / N=10 | `selection_rules_calibrated.yaml` | 2291 s / 2362 s | `figures/fig7-selection-rules-n9-small-fleet.*`, `...-n10-...` |
| Pool size 2, 3, 5; probe rate 1, 5; Q_RIF 0.2, 0.84 | Prequal only | about 107 s each | `results/server-small-fleet/` (git-ignored, about 730 MB) |
| Max probe age 250 ms and 4000 ms, N=6 and N=12 | Prequal only | 106-115 s each | same |

## Other experiments run (ten-server fleet unless noted)

| Item | Result |
|---|---|
| Linear lambda sweep (paper Appendix A) | Mixing latency and RIF at lambda=0.5 stays 13-25% below RIF-only in every variant (calibrated vs fixed alpha, longer phase, N=18), unlike the paper |
| Staged parameter sweep (726 trials, 5.2 h) | Fresh-seed confirmations did not reproduce the paper's ranking; selected profiles are not claimed as a reproduction |
| Budget-matched YARP vs Prequal polling | Sent-message ratio within 1.1% of equal |
| Antagonist shapes (five, single seed) | Equal average lost capacity gives different tails; gradual ramps beat flat ON/OFF episodes; differences not significant |
| LL vs LL-Po2C by client count | LL's nearest-index tie rule piles traffic on two servers (31% at 10 clients, 72% at 100); Po2C stays near 10% each |
| LL tie controls (cyclic, random) | Local counters still miss much server-side work; generator saturation ruled out |
| Local power-of-d | Two choices cut mean p99 by 39-74% vs one; extra choices help little |
| Stale server-RIF vs local choices | Time-based and record-insert strategies of the paper's Figure 4 are not implemented |
| Calibrated Figure 7 profile | Widens the gap to Random/RR/WRR; Prequal and C3 effectively tie |

## Run statistics

`experiments/run_statistics.py` writes `docs/stats/` (`runs.csv`, `trials.csv`, `network.csv`, two charts): every phase and trial including failures, per-run settings (time scale, preflight status), and the network-capture packet counts. Command: `PYTHONPATH=. MPLBACKEND=Agg .venv/bin/python -m experiments.run_statistics --out docs/stats`. `trials.csv` matches each run's `summary.csv` row for row.
The run `n100-s301-c3rerun` is the single rerun of C3 at 70% load, seed 301 (refitted scale 19.2x). It replaces that trial of `n100-s301-303` (a stalled trial, removed from `trials.csv`, `runs.csv` and `network.csv`), so the Fig 7 plot and the stats agree. The rerun has no offline network analysis.
