# Live demo, network emulation and error aversion

Guide for the final evaluation (live presentation and demo) and for Hari's two tasks. All paths are from the repo root with the venv active.

## 1. Live demo (about 5 minutes of runs, no long runs)

The full figure runs take 30-40 minutes at N=9/10 and hours at N=100, so show their saved plots from `figures/` and run only short jobs live.

| Step | Command | Time | What to say |
|---|---|---|---|
| 1. Smoke | `python -m experiments.run_experiment --config experiments/configs/baseline.yaml --out results/demo-smoke` | about 15 s | Four backends, antagonist, clients, metrics end to end |
| 2. Prequal | `python -m experiments.run_experiment --config experiments/configs/selection_rules_calibrated.yaml --servers 9 --policies prequal --repeats 1 --repeat-seeds 201 --no-plot --out results/demo-prequal` | about 2.5 min | Probe pool, HCL selection, async probing at work |
| 3. Baseline | same as step 2 with `--policies wrr --out results/demo-wrr` | about 2.5 min | Compare p99 and errors in `summary.csv` |
| 4. Plots | open `figures/fig6-*` and `figures/fig7-*` | 2 min | Full reproduction results |

Rehearsal on 2026-11-05 (N=9, seed 201): smoke 17 s, Prequal 147 s, WRR 143 s, all exit 0, 0 failures. At 90% load p99 was 431 ms for Prequal and 2711 ms for WRR; at 70% load 413 ms and 1168 ms. One run, one seed: say "in this run".

Rehearse once the day before and keep `results/demo-*` from the rehearsal as a fallback. Start step 2 first and talk through `docs/design.md` while it runs. Never run the 12-hour sweeps live.

## 2. Network realism with `tc netem` (Hari)

Goal: repeat a short run under delay, loss and a bandwidth limit and compare with the localhost baseline. All components use `127.0.0.1` (backend ports from 19000), so emulating on the loopback device `lo` needs no code change.

1. Check the tool works (needs root):
   ```sh
   sudo tc qdisc add dev lo root netem delay 10ms
   ping -c 3 127.0.0.1        # expect about 20 ms: delay applies once per direction
   sudo tc qdisc del dev lo root
   ```
   If `tc` reports an unknown qdisc, the kernel has no `sch_netem` (common on WSL2). Then use a Linux VM (VirtualBox or Multipass), or network namespaces with a veth pair: `ip netns add c; ip link add vc type veth peer name vs; ...` and run clients and backends in separate namespaces. The IITH AI server has no root.
2. Settings to run (one folder each, always the same seed `--repeat-seeds 201`):

   | Name | netem arguments |
   |---|---|
   | baseline | none |
   | d1 / d10 / d50 | `delay 1ms` / `delay 10ms` / `delay 50ms` |
   | l0.1 / l1 | `delay 10ms loss 0.1%` / `delay 10ms loss 1%` |
   | rate | `delay 10ms rate 10mbit` |

3. For each setting:
   ```sh
   sudo tc qdisc add dev lo root netem <arguments>
   python -m experiments.run_experiment --config experiments/configs/selection_rules_calibrated.yaml \
     --servers 9 --policies prequal wrr --repeats 1 --repeat-seeds 201 --no-plot --out results/net-<name>
   sudo tc qdisc del dev lo root       # ALWAYS, even if the run failed
   ```
   `netem` on `lo` affects all localhost traffic, including ssh tunnels and the IDE, so do not leave it on.
4. Collect per setting: p90 and p99 latency, error rate and probe timeout counts from `summary.csv` and the probe counters. Probes time out at 50 ms by default (`probe_timeout_ms`), so d50 and loss runs should show many failed probes; record whether Prequal still beats WRR.
5. Deliver: a table (setting, policy, p99, error rate, probe timeouts), one figure (p99 against delay and loss, Prequal against WRR) in `figures/`, and a section in `docs/experiments.md` with the exact commands.
6. **Adaptive probe timeout (own extension).** The default `probe_timeout_ms` is 50 ms, so at d50 or 1% loss most probes time out and the pool empties. Test two fixes, each on the same netem settings and seed:
   - Config only: `probe_timeout_ms` = 2 x one-way delay + 20 ms (pass it like the other pool keys, as in the sensitivity runs).
   - Adaptive: per-server EWMA of probe round-trip time in `load_balancer/src/probe_manager.cpp`; timeout = `max(50 ms, 3 x EWMA)`, capped near 500 ms; config key `probe_timeout_adaptive` (default false).
   Report p99, error rate, probe timeout count and pool size for default, config-only and adaptive. A recovery of p99 toward the localhost baseline is the result to show. Add a unit test that the adaptive timeout grows with measured RTT and respects the cap.

## 3. Error aversion (Hari)

Problem (paper, sinkholing): a backend that fails every request fast reports low RIF and low latency, so Prequal sends it more traffic. `load_balancer/src/policies/prequal.cpp` already skips servers marked unhealthy (`unhealthy_after = 3` consecutive errors, then a 1 s cooldown). That is coarse: a server failing 50% of requests is never marked unhealthy because successes reset the count.

Design (not implemented; the file and function names below are the code it would touch):

1. **Fault injection in the backend** (it has no error flag yet; `backend/src/main.cpp` usage lists none): add `--error-rate p`. In the work path draw `uniform(0,1) < p` from a seeded RNG and reply with an error status immediately, without doing the work. Probes must still be answered normally. Add a unit or integration test in `backend/tests/`.
2. **Error signal in the client** (`load_balancer/include/server_state.h`, `src/server_state.cpp`): add a per-server EWMA of failures, updated in `on_complete(server, latency_us, ok, ...)` (alpha 0.2, same style as the latency EWMA), and `double error_ewma(int server) const`.
3. **Use it in selection** (`policies/prequal.cpp`, where the `eligible` mask is built from `healthy_indices`): also exclude servers with `error_ewma > err_threshold` (default 0.5, config key `err_threshold`). Fail open: if every server is excluded, ignore the filter. Add a config switch `error_aversion` (default true) so the same binary runs both variants.
4. Optional, if the filter is not enough: when ranking cold probes, inflate the probe latency by `1 / (1 - error_ewma)`.
5. **Tests**: a unit test with a fake `ServerState` where one server has `error_ewma = 0.9` and the lowest RIF and latency: it must not be chosen; with `error_aversion=false` it must be chosen; with all servers bad, selection still returns a server.
6. **Experiment**: 5 backends, one with `--error-rate 1.0` (repeat with 0.5). Run Prequal with `error_aversion=false` and `true`, same seed. Report the share of requests sent to the bad backend, error count and p99. Expected: without the filter the bad server gets a disproportionate share; with it, almost none after a short warm-up. Deliver a bar figure in `figures/` and a short section in `docs/experiments.md`.

Definition of done: code, tests passing, one experiment figure, docs section. Do not edit other people's files beyond what the steps name.
