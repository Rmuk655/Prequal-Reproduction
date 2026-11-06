# Real-process reproduction

Each client process owns its load balancer and its private asynchronous probe
pool. Queries go directly over persistent TCP RPC connections to backend
processes. Backend readers answer probes independently of the CPU work queue.
The antagonist is an embedded CPU-availability controller, not an executable.

## Build and run

Figure 7 defaults to two load panels, reference-time latency, and a focused
axis based on non-Random/RR/WRR percentiles and seed ranges. It rounds twice
their largest displayed percentile up to a 1/2/5-based limit (for example,
a 655 ms focused tail selects a 2000 ms axis). The limit adapts to each run;
it is not fixed at two seconds. Full-range `auto` instead uses 10% headroom.
This keeps C3, Prequal, Linear, YARP-Po2C and LL variants visible even when the
three simple baselines have much larger tails. Dark/light bars are mean per-seed p90/p99; black lines span
the minimum and maximum per-seed p99, not a confidence interval. Finite values
beyond the axis retain their numeric labels with `>`; TO/ERR denotes censored
quantiles. LL cyclic/random tie controls are included when present.
Use `--figure7-max-ms 5000` to explicitly cap the axis, or `--no-reference-time`
for wall-clock milliseconds. `--figure7-max-ms auto` fits all policies;
`--figure7-max-ms focus` selects the default focused scaling.
These display defaults do not change experiment timing or Figure 6.
Figure 7 uses a clean heading; calibration labels, scaling provenance and
axis explanations remain in the saved metadata rather than the plot title.
The x-axis still identifies reference-time scaling, and censored/clipped
values retain `TO`, `ERR` and `>` markers. A bottom caption explains the bar
percentiles and actual truncation limit. Counts beside each policy are
timeouts when all recorded failures are timeouts, otherwise total failures;
zero counts are omitted. One legend above both panels explains the bar
percentiles and the per-seed p99 dots with capped min-max whiskers.
The caption uses the recorded deadline in displayed time; a 5-reference-second
timeout is longer than five wall-clock seconds when the experiment is scaled.
PNG exports are published atomically, and the layout reserves space for both
load panels and the caption.

Redraw an existing Figure 7 without raw data or a new experiment:

```sh
python -m metrics.analysis --from-summaries "$RUN/manifest.json" \
  --figure7-max-ms focus --out "$RUN/redraw-focused"
```

This uses the adjacent `summary.csv`. A saved `figure7-replot.json` can be used
instead; it preserves its original view unless an axis override is supplied.

New default Figure 7 comparisons use **`least_loaded_random`**: uniform selection
among minimum client-local RIF ties, labelled LL-random. This replaces the
nearest-index LL baseline in new experiment profiles, not in archived results.
The legacy `least_loaded` and forward `least_loaded_cyclic` remain explicit
choices; a full Figure 7 comparison can use any one of these LL modes. Multiple
LL modes in a diagnostic comparison require `--no-plot`.

The runner and Figure 6/7 profiles use **ten workers per backend, independent of
server count or packing**. `--workers N` overrides this explicitly. Previously,
automatic worker sizing switched from multiple workers on dedicated cores to
one when packed, changing service residency and requests in flight even if
nominal CPU load was preserved. Ten workers is a measured starting model, not
the paper's published worker count; validate a short pilot before a full run.

The extra **matched packing screen is off by default**. Enable it with
`--auto-fit --check-workload-preflight`, or use `--preflight-only` to run
the screen without the full measurement. Both the direct runner and
`reproduce_scaled` support the opt-in flag. Calibration, CPU quota checks
and normal time/probe scaling still run without this extra screen.
It compares the same small fleet (up to ten servers) on dedicated cores and at
the requested packing factor, keeping workers, CPU work, client processes and
seeds fixed. Each layout runs Random and Prequal at 70% load for two seeds,
with six-reference-second phases and two seconds of warmup. Service/queue
distributions, CPU use, occupancy and Prequal observation age are compared using
the workload validator's declared tolerances. Missing required diagnostics,
request failures or out-of-tolerance measurements stop the long run and retain
both pilot datasets plus `packing-preflight/packing-preflight.json`.

Each trial now publishes one **shared antagonist epoch at the scheduled client
start**, after backends are ready. Backend schedules wait for the atomically
published `antagonist-start-us.json` and use its monotonic timestamp, not their
individual launch times. This removes the unscaled startup-age difference
between dedicated and packed trials. The screen requires aligned epochs and
also checks measured antagonist exposure. Historical launch-clock runs remain
historical; their clocks are not relabelled by reanalysis. Rebuild
`backend_server` after pulling this change.

This screens **internal packing consistency**, not paper fidelity, all
100-server effects, WRR-specific report freshness or statistical equivalence.
Physical quota periods and metrics cadence remain unscaled. A passing small
pilot does not guarantee that one client core sustains the full fleet. If the
pilot is smaller than the packing factor, it underfills the packed core and
does not validate full-core contention; the report records that fill fraction.
Hosts need at least three backend cores for the dedicated reference.
`--skip-workload-preflight` remains an explicit override, recorded in the
manifest; omitting the opt-in flag also records that the screen was not run.
Figure 6 retains its unvalidated-scaling note; Figure 7 keeps that provenance
in metadata without adding it to the clean heading.
On rejection, the error and saved report suggest the maximum **dedicated**
fleet within the resolved backend-core budget and retry arguments. For example,
eleven available physical cores with one client core and one other-work core
permit nine dedicated servers and nine matched clients. A smaller explicit
`--server-cores` budget reduces that suggestion. The runner does not silently
change the requested fleet, infer a maximum validated packed fleet from one
rejection, or bypass the gate. Retry without `--auto-fit`/`--server-cores` and
reset allocation, burst and pool sizing to `auto` as the error specifies.
The separate full workload-scaling validator uses its own declared checks.

Run only the screen, without starting the full experiment:

```sh
python -u -m experiments.packing_preflight --servers 100 \
  --out "$HOME/prequal-results/packing-screen-$(date +%Y%m%d-%H%M%S)"
```

For a broader **short calibrated policy comparison** on a host with eleven
available physical cores:

```sh
MPLBACKEND=Agg OPENBLAS_NUM_THREADS=1 python -u -m experiments.packing_mini_run \
  --servers 9 --packing 3 \
  --out "$HOME/prequal-results/packing-mini-$(date +%Y%m%d-%H%M%S)"
```

This compares the same nine servers/clients, ten workers per server and seed
201 on dedicated cores versus three servers per core. Both layouts get fresh
CPU calibration and shared client-start antagonist clocks. Random, RR, WRR,
YARP-Po2C, Linear, C3 and Prequal run at 70% load; short 50%/110% Figure 6 ramps
then check CPU/latency plotting using the same model. Six-reference-second
phases and two seconds of warmup keep this a diagnostic, not a benchmark or a
paper-fidelity gate. It saves `packing-comparison.png/.csv`, workload reports
and both Figure 6 plots before pruning raw rows. `--keep-raw` preserves them.
`--resume` can reuse matching completed measurements from a failed driver run;
it does not resume a partially measured phase.

To use the earlier calibrated Figure 7 workload and all nine policies in
that same short, one-seed control, add:

```sh
  --config experiments/configs/selection_rules_calibrated.yaml \
  --loads .7 .9 \
  --policies random round_robin wrr least_loaded ll_po2c yarp_po2c linear c3 prequal
```

This also renders a focused Figure 7 for each layout. It preserves the
calibrated workload parameters (8x antagonist, Q_RIF=.50, Linear lambda=.10),
but still uses the mini-run's short phases and seed 201 rather than the
profile's full durations and three repeats.

Client execution has a separate process watchdog: scheduled duration plus one
request-timeout interval for drain, then an exit grace of
`max(120 wall seconds, 5% of scheduled duration)`. Override the grace with
`--client-exit-grace-seconds 900` in either `run_experiment` or
`reproduce_scaled`. This allowance is not reference-time-scaled and does not
change arrivals, per-request deadlines, measured latency or phase boundaries.
It accommodates delayed completion/output/shutdown, not unlimited hangs.
Each trial records its budget in `client-execution.json`; a watchdog failure
saves client PIDs, exit status, CSV sizes, log tails and Linux process status
in `client-timeout.json` before cleanup. Inspect these before increasing the
allowance: more time cannot fix a deadlock or restore missing requests.
Timeout diagnostics include both published CSV and in-progress `.csv.tmp`
sizes. During cleanup, generator processes receive SIGTERM first while
backends remain available for drain. They get at least 300 wall seconds to
exit, extended to the request-drain plus client-exit allowance when larger;
other children retain the short 10-second cleanup bound. SIGKILL escalation
is logged, and a cleanup error no longer hides the original experiment error.
For WSL, prefer the Linux filesystem (for example `~/Prequal-Reproduction`)
over `/mnt/c` for large experiment outputs, and prevent host sleep during runs.

Client output is written to `client-N.csv.tmp` in the destination directory,
closed with error checks, then atomically renamed to `client-N.csv`. Interrupted
or failed writes retain their temporary file; they do not publish partial CSVs
or replace an earlier final file on a write failure. This is atomic publication,
not power-loss durability or proof of a completed experiment: require a
successful manifest too. Client logs now flush progress messages for arrival
completion, drain, CSV writing, and routing-worker shutdown. Main analysis
and client-based network diagnostics reject unfinished `.csv.tmp` files,
missing final newlines, malformed CSV quoting, invalid headers, and wrong
column counts anywhere in the data. Valid header-only zero-arrival streams
remain supported when other streams contain requests.

The hosted-runner workflow retains `--allow-shared-cores` as an explicit
functional-test fallback when separate backend/client cores are unavailable.
It preserves 100 generator processes with `--client-processes 100` and uses
`--time-scale 1`, rather than the automatic reference-time scaling used by
regular reproductions. This fallback does not enforce per-backend quotas or
provide performance isolation. Do not combine it with `--auto-fit`,
`--servers-per-core`, or multiple client cores; those are the separate,
quota-validated portable-layout mode.

### Wireshark/Lua demonstration

For a **new live capture with automatic antagonist overlays**, run from the
repository root after other experiments finish:

```sh
python -u -m experiments.live_antagonist_demo \
  --out results/live-antagonist-demo
```

This defaults to 100 backends and 100 logical clients on eight backend cores,
70% offered load, one fresh shared calibration, and sequential Prequal/WRR
trials with the same seed. It refuses overlapping repository experiments and
existing output directories. It needs the normal compiled backend/generator,
TShark, and capture permissions (`bash experiments/setup_network_monitor.sh`).
Use `--dry-run` to inspect settings without launching anything.

The demo intentionally uses periodic, per-server seeded 2s ON/8s OFF
reference-time episodes with 8x reduced capacity, not natural production
antagonists. All timers scale together; report budgets are not retuned.
Each capture spans 30 reference seconds (three cycles). At a 14x time factor,
allow roughly 20 minutes including calibration, warmup and drain for both
policies. This is diagnostic traffic, not a zero-overhead performance run.

`antagonist-overlay.png` updates after each policy finishes; it is **not a
continuously refreshed chart during capture**. Blue shows application QUERY/s
decoded from the real PCAP by TShark and `metrics/prequal_rpc.lua`. Red
hatching/shading overlays antagonist ON state from backend `available`
samples. Both policies use common QPS scales and server IDs; trace servers
are selected by ON/OFF exposure, never by the apparent algorithm advantage.
The red signal represents synthetic capacity pacing, not measured host CPU
interference. Actual transitions are sampled, not inferred from the schedule.

`antagonist-overlay.json` includes per-server ON/OFF exposure and conditional
QPS, packet/Lua/backend-data hashes, clock alignment information, and a
constrained-routing ratio versus a time-bin uniform-routing baseline.
Below one means fewer requests to constrained servers than uniform routing
would predict; it does not prove causation or that Prequal routes zero
requests there. WRR may also adapt. The script does not enforce a winner.
`packets-*.queries.csv` preserves deduplicated Lua-decoded query timestamps;
the original PCAPs remain under each policy's trial directory for Wireshark.
Capture drops, early packet-limit termination, missing capacity coverage and
clock discontinuities fail explicitly instead of producing a misleading plot.
Wall/monotonic anchors are measured together; backend starts still use RPC
midpoint estimates and capacity transitions have the recorded sampling
uncertainty. Sequential runs do not have exactly synchronized transitions.

Decode a saved capture directly, without using any client CSV measurements:

```sh
python -m experiments.analyze_network \
  --capture results/figure7-workload-similarity-100-20261103-r1/current-100/controls-prequal-0.7-seed3103/prequal-70-r0/network-prequal-0.plan.capture.json \
  --out results/wireshark-demo/prequal
```

The new output prefix produces a PNG, decoded per-second/per-backend RPC-count
CSV, TShark log, and JSON provenance containing the exact Lua decoder command
and SHA-256 hashes of the PCAP and Lua script. Reusing an output prefix fails
explicitly. This is live decoding of recorded traffic, not a new experiment.
Packet-only charts show RPC traffic over time and mean application QPS per
backend during the capture. They do not reconstruct probe pools or queueing
latency from packets. Short capture windows cannot establish full-run balance.

Combined `*-diagnostics.png` dashboards use client logs for full-window mean
and median one-second per-backend QPS (including zero bins), with the packet
RPC timeline appended when available. They are not packet-only evidence.
Pool axes use absolute values from zero to configured capacity, without offsets.
New instrumented WRR CSVs also include selected effective weight/share,
healthy-weight CV, latest telemetry age, the age of the report actually used
to compute the selected weight, and static-fallback status. These are
selection-sampled client-local diagnostics, not full-fleet weight snapshots.
Older runs explicitly show that weight history was not recorded.

```sh
cmake -S . -B build -DCMAKE_BUILD_TYPE=RelWithDebInfo
cmake --build build -j4
ctest --test-dir build --output-on-failure
python -m pip install -r experiments/requirements.txt
python -m unittest discover -s tests -p 'test_*.py'

python experiments/run_experiment.py --config experiments/configs/baseline.yaml \
  --out results/smoke
python experiments/run_experiment.py --config experiments/configs/load_ramp.yaml \
  --out results/figure6
python experiments/run_experiment.py --config experiments/configs/selection_rules.yaml \
  --out results/figure7
python experiments/run_experiment.py --config experiments/configs/selection_rules_calibrated.yaml \
  --out results/figure7-reference-tuned
```

Output directories must not already exist. Every experiment retains its exact
commands, seeds, topology, calibration, per-request CSVs, backend CPU samples,
and process logs. A failed trial fails the experiment, rather than producing a
zero-valued latency bar. Children are terminated and reaped on success, failure,
or interruption. No unrelated process is signalled.

The Figure 6, Figure 7 and calibrated Figure 7 profiles default to `servers: auto`:
the number of physical cores available in the current CPU affinity mask minus
one core reserved for clients. One logical CPU is selected per backend core;
all clients share up to two SMT threads of the reserved core. SMT siblings are
**one physical core**, not independent cores. At least four available physical
cores are required for three servers and the client core. The runner refuses
oversubscription. Under WSL, this uses the topology exposed by Linux, which may
not describe the host's physical or heterogeneous cores accurately. Pinning
does not isolate a core from other users or activity on its SMT sibling.

Change only `servers` in the YAML, or pass `--servers N`, to resize regular runs.
With `clients: auto`, the client count equals N. Figure 6/7 profiles keep ten
workers per backend; they share the assigned backend core and do not reserve
additional cores. `--workers auto` also resolves to ten; automatic CPU placement
does not change worker count. The automatic pool
targets `max(4, floor(.16*N))`: the paper's **16 retained entries per client
at N=100**, with a four-entry target floor for small fleets such as N=10.
It is capped below N and reduced when necessary to keep
`(1-m/N)*r_probe-r_remove > 0`, with an absolute minimum of two when four
cannot fit. All three profiles therefore use exactly 16 at N=100; this is not
16 probes per request. `--pool-fraction F` explicitly overrides the default
.16 ratio while retaining the four-entry target floor. Default probes/query
are `min(3,N)`, and removals/query are `min(1,(N-2)*r_probe/(2*N))`: this retains
3/1 at ten and nine servers, while allowing a valid pool at three servers.
Explicit numeric clients, workers, pool sizes and rates remain overrides;
invalid explicit settings fail rather than being silently adjusted.

```sh
# Auto-detect layout and calibrate each regular experiment:
MPLBACKEND=Agg python -m experiments.run_experiment \
  --config experiments/configs/load_ramp.yaml --out results/figure6-new
MPLBACKEND=Agg python -m experiments.run_experiment \
  --config experiments/configs/selection_rules.yaml --out results/figure7-new
# Choose nine servers; clients/workers become nine and the pool four:
MPLBACKEND=Agg python -m experiments.run_experiment \
  --config experiments/configs/selection_rules_calibrated.yaml \
  --servers 9 --out results/figure7-nine
```

The earlier portable defaults of .4/.6 of the fleet preserved small-fleet
experimental ratios, not the paper's 16-entry pool. Those defaults have been
replaced by the paper's .16 ratio plus the small-fleet floor of four.
In particular, results under
`results/shared-core-full-100-20261102-0248` used 40 entries; that batch was
stopped and preserved, and must not be labelled a 16-entry-pool reproduction.
The corrected rerun explicitly supplies `--pool-size 16` for every calibration
and Figure 6/7 experiment, and uses a new output directory.

Changing fleet size alone does not rescale work costs or policy budgets.
Shared-core packing scales CPU shares, and measured per-server throughput
now determines the time scaling described below. Calibration automatically
measures this fleet's nominal QPS and Linear alpha. These are
scaled experiments, not a promise of numerical agreement with the paper.
Historical results below retain their original ten-server layouts.

### Shared cores with hard backend CPU quotas

Use **`--auto-fit --servers N`** to automatically pack the user-selected fleet.
It reserves **one physical core for clients and one for other work**, even
without network capture. `--client-cores C` explicitly changes the client
reservation. It is opt-in: dedicated CPU placement is unchanged.
`--clients-per-cpu 50` targets one generator CPU per 50 logical clients, rounded
up, but uses only the logical CPUs within the reserved client cores. Larger
client fleets do not silently take additional backend cores; they share the
client budget. Check dispatch delays or increase `--client-cores` if that budget
cannot sustain the offered load.
`--server-cores B` optionally limits the backend physical-core budget;
otherwise all cores remaining after both reservations are available. With nine
physical cores and 100 servers, this gives seven backend cores, at most fifteen
servers per core (six groups of fifteen and one of ten), and ten workers per
server. The runner computes
`K=ceil(servers/B)` and caps every backend at `1/K` CPU, rounded **down** to
0.01 percentage-point precision for systemd. Thus 100 servers on eight cores
use up to 13/core, each capped at 7.69%, never rounded above the target.
A partially populated
last core does not raise its servers' quotas. Impossible client reservations
or explicit core budgets fail before launching processes; it never
oversubscribes the requested core budget. The client ratio is a sizing
heuristic, not a guarantee of adequate request-generation throughput.

```sh
# 100 servers on five backend physical cores: 20/core, each capped at 5%.
# 100 logical clients reserve two logical CPUs, on separate physical core(s).
MPLBACKEND=Agg python -m experiments.run_experiment \
  --figure smoke --servers 100 --auto-fit --server-cores 5 \
  --calibration-seconds 10 --phase-seconds 5 --warmup-seconds 1 \
  --out results/auto-fit-100-new

# Also accepted by regular Figure 6/7 runs and the two sweeps:
MPLBACKEND=Agg python -m experiments.run_experiment \
  --config experiments/configs/selection_rules.yaml \
  --servers 100 --auto-fit --server-cores 5 --out results/auto-fit-figure7-new
```

The Figure 7 parameter sweep reserves client CPUs for its **largest** context
(four times the starting clients), so all contexts retain identical backend
packing, quotas and pinning. Generator CPU sizing stays within the declared
client-core budget even for the largest context. To provide eight logical
client CPUs on a two-way-SMT host, explicitly reserve `--client-cores 4`.
The antagonist-shape sweep does not vary client count.

**Neither mode provides exclusive cores.** Quotas throttle these backends when
their CPU-time budgets are exhausted, but do not prevent unrelated Linux
processes from running on the same cores. WSL also shares the Windows host.
Every run warns about this explicitly. Exclusive CPU partitions require
separate administrator-managed host configuration; this runner never moves
or changes unrelated processes.

The opt-in `--servers-per-core K` packs consecutive groups of K backends onto
the same logical CPU of each physical core. `--client-cores C` reserves C
separate physical cores for clients. Automatic server count is
`(available_physical_cores-C)*K`; explicit `--servers N` still checks that
`ceil(N/K)+C` cores are available. Backend and client SMT siblings never overlap.

When K > 1, every backend runs in its own transient **user systemd service**
with cgroup v2 `CPUQuota=100/K%` and a requested 100 ms quota period. This caps
all backend threads together, including network and probe handling, not just
work threads. For K=10, `cpu.max` is `10000 100000`: up to 10 ms of CPU per
100 ms period, not an instantaneous 10% limit or a guaranteed CPU reservation.
Each group is pinned to one logical CPU; it does not gain a second execution
lane from the core's SMT sibling. Ancestor quotas and other host activity may
reduce capacity further.

This requires a working user systemd manager with the CPU controller delegated.
The runner probes quota support before creating the output directory and
reads back the probe's actual `cpu.max`, then verifies each live backend's
actual quota and affinity. Missing cgroup v2 CPU support, a missing user
systemd manager or an unenforced quota is an error. Docker is not used or
required by this mode. It never uses sudo,
modifies global cgroup settings, or silently falls back to unbounded execution.
Owned units have random `prequal-backend-*` names and are stopped on normal
completion, exceptions and keyboard interruption. As with other process
launchers, killing the Python runner with SIGKILL bypasses its cleanup.
Each backend retains a `server-N.cgroup.json` with the cgroup path, actual
`cpu.max`, affinity, process CPU usage and throttling counters. Backend CSV
CPU plots still measure **work-thread CPU only**, not the whole-cgroup CPU.

Figure 6 normalizes each backend by **its own scaled allocation**, not by a
whole physical core: with 13 backends/core, 100% on the plot means 1.9225% of
one core; its whole-process cap is 7.69% of a core. Do not divide the plotted
percentage by 13 again. Figure 6 CPU heatmaps now default to aligned **one
reference-second** windows of cumulative CPU counters (one
observation/backend/window), rather than ratios over short, jittery logging
intervals. Previously five reference seconds were averaged, which hid short
CPU changes in small fleets; this was smoothing, not a second time-scale
division. Each run multiplies the new one-second window by its own time scale;
there is no fixed 71-second window or dependency on a 100-server fleet.
Counter values are interpolated at covered window
boundaries; no uncovered windows are extrapolated and no utilization values
are clipped. The heatmap keeps the observed burst range, which can exceed the
paper's 250% axis. `figure6-cpu-windows.csv` preserves the plotted observations.

Shared-core Figure 6 runs now default to **25, 35, 50, 70, 80, 100, 120, 140,
160%** of calibrated nominal allocation. This deliberately starts below the
paper's 75% to expose the low-load regime despite shared scheduling and
whole-process control-plane overhead. Dedicated-core runs retain the paper's
75--174% ramp. `--loads .25 .5 .75 1 1.25` overrides either ramp; the same
loads and QPS apply to both policies and labels retain their actual fractions
of nominal allocation. Calibration measures work CPU, not a policy-specific
loss-free saturation rate; lower starting loads do not guarantee the paper's
deadline behavior.

Redraw a saved run without changing its raw data, original plots or load labels:

```sh
MPLBACKEND=Agg python metrics/analysis.py \
  results/shared-core-full-100-pool16-20261102-r1/figure6-seed201/manifest.json \
  --out results/figure6-seed201-cpu-redraw
```

#### Recovering analysis and reducing result storage

Direct `experiments.run_experiment` CLI runs now remove raw request/server CSVs
and trial captures **after successful analysis**, only when phase summaries
match all completed trials and Figure 6 plot bundles cover every seed.
`experiments.reproduce_scaled` defers this until both figures' network analysis
also succeeds. Matched packing pilots retain their workload/freshness reports
before pruning their raw rows, including a rejected screen. Use `--keep-raw`
when further raw-level diagnostics or alternate Figure 6 binning are needed.
Programmatic `runner.run()` callers retain raw data for their own dependent
analysis; this prevents breaking sweep drivers that consume rows after return.

Charts, summaries, replot bundles, manifests and diagnostic reports remain.
Empty per-process logs are removed; logs containing diagnostics are retained.
Figure 7 supports `metrics.analysis --from-summaries` too, using
`figure7-replot.json` (exact saved view) or an archived
`figure7-summary-replot.json` (default summary view). A retained Figure 6 bundle
supports its saved view, not arbitrary future binning or selection.
Measurements interrupted before usable summaries are **not deleted**.

Preview cleanup of old local results, then apply it:

```sh
python -m experiments.retain_results results
python -m experiments.retain_results results --apply --compress-uncertified
```

`--prepare-figure6` additionally streams legacy Figure 6 rows into per-seed,
full-range wall-time plot bundles before pruning. Original chart images are
never overwritten. Uncertified request files can instead be losslessly
compressed with verification; backend CSVs stay readable for CPU plots.
Every processed result receives `retention.json`; cross-result references or
invalid inputs are explicitly reported and preserved. Do not run archive
cleanup against active measurements. Pruning is irreversible: new network or
per-request investigations require `--keep-raw` in the original run.

Before treating a time-scaled run as a faithful workload, audit its physical
relationships using the saved client and backend measurements:

```sh
RUN="$HOME/prequal-results/reproduction-100x100-YOUR-TIMESTAMP"
python -m experiments.workload_preflight "$RUN/figure6/manifest.json" \
  --out "$RUN/workload-preflight-$(date +%Y%m%d-%H%M%S)"
```

This streams requests and backend counters; it never starts measurements,
alters raw files, or relabels a manifest. It assesses trial zero
by default; `--trial-index N` selects another. JSON/CSV report per-client and
per-server QPS, mean service/response time, clipped time-weighted client
occupancy, sampled server RIF, actual worker CPU relative to allocation,
client-local zero/minimum-tie fractions when instrumented, and antagonist
periods relative to service time. The report explicitly says fidelity is **not
established automatically**: compare against a declared reference, not a desired
policy ordering. Selected minimum RIF being zero does not mean all destinations
are zero, and client-local zero does not imply an idle backend.

Calibrating nominal CPU throughput does not preserve all these relationships.
In particular, legacy automatic sizing used one worker per packed backend and
multiple workers on dedicated cores; the profiles now keep ten across packing.
Hold worker count and client placement fixed when isolating packing. Cgroup
quota periods and OS scheduling are physical
timers, not rescaled paper timers. The paper's Section 5 allocates each server
10% of an entire multicore **machine**, not 0.1 of one core, and Figure 6 reports
about 80 ms median latency below allocation at its 75% initial load:
https://www.usenix.org/system/files/nsdi24-wydrowski.pdf
These facts do not supply a universal worker-count/concurrency target. Do not
declare equivalence or start a long confirmation merely because capacity or
normalized plots look similar.

Analysis streams client rows instead of retaining their string dictionaries.
Exact nearest-rank percentiles use compact numeric arrays (8 bytes per sample),
partitioned in place without repeatedly sorting full copies. At most three
arrays are retained: penalized latency, dispatch delay when recorded, and queue
time for successful requests when recorded. Thus 3.3 million requests require
at most about 76 MiB of numeric samples, plus array capacity, window metadata,
CPU samples and plotting overhead; this is not a bound on total process RAM.
Statistics, warmup boundaries, failure penalties and equal seed weighting are
unchanged. This applies to the main Figure 6/7 analysis; other per-request
diagnostic scripts may still materialize rows.

Network diagnostics also stream the client CSVs, retaining only policy-specific
8-byte numeric columns rather than full request dictionaries. Exact report-age
percentiles and the existing per-second means are unchanged. Stable numeric
sorting preserves each client's dispatch-ordered expiry deltas, including
dispatch ties and exclusion of its first observation. Memory still scales with
the numeric observations; it is not constant-memory analysis.

If network analysis was interrupted, preserve its partial directory and rerun
into a new one after stopping the old analyzer:

```sh
RUN="$HOME/prequal-results/reproduction-100x100-YOUR-TIMESTAMP"
python -u -m experiments.analyze_network "$RUN/figure6/manifest.json" \
  --out "$RUN/figure6-network-recovered-$(date +%Y%m%d-%H%M%S)"
```

The same command accepts `figure7/manifest.json`. Each trial gets diagnostic
PNGs and `transport-pool-summary.json`; saved captures are decoded with TShark.
This starts no measurements and never modifies the original manifest or raw
data. The manifest must already be `complete`; an interrupted measurement run
must not be relabelled complete just to bypass this check. Progress messages
identify the trial being streamed and each phase being plotted.

If measurements completed but analysis crashed, use the saved **figure-level**
manifest, not `batch.json`. No calibration or experiment processes are started:

```sh
# Replace this with the existing run directory. The recovery output must be new.
RUN="$HOME/prequal-results/reproduction-100x100-YOUR-TIMESTAMP"
MPLBACKEND=Agg python -m metrics.analysis "$RUN/figure6/manifest.json" \
  --out "$RUN/figure6-recovered"
```

The original manifest is not modified or relabelled complete. A failed/running
status can reflect an analysis failure, but all requested Figure 6 trials must
be present. Missing trials, unfinished `.csv.tmp` files and malformed/truncated
CSVs remain errors; this command cannot recover missing measurements.

Every newly rendered Figure 6 also saves `figure6-replot.json`: a self-contained
bundle of the displayed latency-window summaries, CPU windows, manifest and
plot options. It redraws the **same aggregation and view**, without reading any
raw request/server files:

```sh
MPLBACKEND=Agg python -m metrics.analysis \
  --from-summaries "$RUN/figure6-recovered/figure6-replot.json" \
  --out "$RUN/figure6-redrawn"
```

Keep that bundle, `summary.csv`, the original manifests/calibration and desired
figures for a compact, fixed-view archive. `summary.csv` alone cannot reconstruct
Figure 6's latency/error timeline or CPU heatmap. Changed time windows, excluded
loads, individual-seed views and new routing diagnostics require the raw data.
Nothing is automatically deleted or downsampled.

For lossless space reduction, after all experiments and offline diagnostics
finish, client CSVs can be compressed with `gzip` (for example,
`gzip -- "$RUN/figure6/ramp-r0/client-0.csv"`). The main analysis reads
`client-*.csv.gz` directly with the same validation, including gzip integrity;
network diagnostics use the same streaming reader.
Do not keep both the plain and compressed copy of a client CSV in a trial:
analysis rejects duplicates rather than double-counting them. Other diagnostic
scripts are not guaranteed to support compressed inputs; retain raw files or
decompress before using those tools. Do not compress files used by an active run.

The accepted Figure 6 presentation is now the default for new experiments and
saved-run analysis: **one reference-second latency windows, five
reference-second CPU windows, equal-weight means across seeds with min-max
shading, reference-time axes, and a view starting at the first load at least
50%**. The 25%/35% lead-ins remain recorded and included in `summary.csv`; they
are omitted only from this view, not reclassified as warmup or deleted.
Custom ramps entirely below 50% retain their full range. The dedicated-core
75--174% ramp is unchanged. Figure 7 plotting defaults are unchanged.

All fleet sizes, including 10, 50 and 100 servers, use their manifest's own
scale `S`: latency windows are `S` wall-clock seconds and CPU windows are
`5*S`. Fleet size alone does not determine `S`; measured **per-server**
throughput does. At `S=1`, those windows are one and five wall-clock seconds.

Average each window's per-seed percentiles with equal seed weights; shading
shows the minimum and maximum across seeds, not a confidence interval. This is
not the percentile of pooled requests. Timeouts and failures remain included.
The CPU heatmap counts observations from all seeds. Exported window CSVs retain
wall-clock units. `figure6-plot-settings.json` records resolved window widths,
time units, selected trials and omitted loads so a redraw is auditable.

```sh
MPLBACKEND=Agg python metrics/analysis.py \
  results/scaled-paper-100-monitored-20261102-r1/figure6/manifest.json \
  --out results/scaled-paper-100-monitored-20261102-r1-redraw/figure6-default-frozen
MPLBACKEND=Agg python metrics/analysis.py \
  results/scaled-paper-100-monitored-20261102-r1/figure7/manifest.json \
  --out results/scaled-paper-100-monitored-20261102-r1-redraw/figure7 \
  --reference-time
```

`--reference-time` divides plotted latency and elapsed time by the manifest's
time scale, and converts plotted errors/s to errors/reference-second. Figure 7
then ends at **5000 reference ms**. Its original approximately 72-second
wall-clock timeout corresponds to five reference seconds; reference-time
numbers are not measurements of actual wall-clock latency. Figure 7 already
uses the mean of per-repeat p90/p99 values. Its labels occupy separate rows to
avoid collisions for short bars. To explicitly restore a full-range,
single-seed, one-wall-clock-second latency / five-wall-clock-second CPU
presentation, use `--no-combine-seeds --no-reference-time
--latency-window-seconds 1 --cpu-window-seconds 5 --minimum-load 0`.

The paper (§5.1–5.2, Figures 6–7) does not specify the latency histogram window
or cross-run averaging. The aggregation above is an explicit reproduction
choice, not a claim about the paper's method. It reduces sampling noise but
cannot remove differences from shared-core scheduling, antagonist behavior or
the different load ramp.

`--cpu-window-seconds` independently sets the CPU counter window in wall-clock
seconds. For that historical Figure 6 view, five reference seconds correspond to
`5 * 14.28084061371768 = 71.4042030685884` wall-clock seconds. This is a declared
averaging choice, not a reconstruction of the paper's unspecified Figure 6
window. CPU utilization remains work-thread CPU divided by nominal allocation;
simulated capacity loss is not added to measured utilization. The throughput
scale alone does not establish latency-distribution equivalence to the paper.

The three Figure 6/7 YAML profiles use `allocation: auto` and `burst: auto`:
these resolve to one quarter of the rounded quota and the rounded quota
respectively (`.25/K` and `1/K` when exactly representable). Numeric overrides are
absolute CPU units and must fit the quota; they are not divided again.
Worker defaults remain ten per backend in dedicated and packed layouts.
Auto-fit uses the reserved client logical CPUs for generator processes
hosting N independent logical clients. This avoids launching N workers and N
client processes per backend merely because the fleet is large. Explicit
worker/client-process counts remain supported. Clients may use up to two SMT
threads from each reserved client core.

Antagonist severity uses the **scaled backend burst**, never an unscaled whole
core: `--antagonist-multiplier 8` leaves `burst/8` during ON episodes. A 10%
backend share therefore becomes 1.25% of a core; a 7.69% share becomes
0.96125%. This is remaining availability, not extra CPU burned by an antagonist.
The regular Figure 6/7 profiles instead use multiplier **0**, which protects
the allocation floor: their 7.69% burst falls to 1.9225% (one quarter of the
share), not one eighth. Their saved server CSVs confirm those two rates.
No severity setting is silently changed when packing servers. New manifests
record `antagonist_on_capacity` and `antagonist_off_capacity` in physical-core
units alongside the allocation and hard whole-process quota.

```sh
# On this 11-core WSL topology: nine backend cores and two client cores.
# A short real-process calibration plus WRR/Prequal smoke trial:
MPLBACKEND=Agg OPENBLAS_NUM_THREADS=1 python -m experiments.run_experiment \
  --figure smoke --servers 90 --servers-per-core 10 --client-cores 2 \
  --calibration-seconds 10 --phase-seconds 5 --warmup-seconds 1 \
  --out results/shared-core-smoke-new

# The same packing works with the regular Figure 6/7 configs:
MPLBACKEND=Agg python -m experiments.run_experiment \
  --config experiments/configs/load_ramp.yaml \
  --servers-per-core 10 --client-cores 2 --out results/shared-core-figure6-new
MPLBACKEND=Agg python -m experiments.run_experiment \
  --config experiments/configs/selection_rules.yaml \
  --servers-per-core 10 --client-cores 2 --out results/shared-core-figure7-new
MPLBACKEND=Agg python -m experiments.sweep_figure7 \
  --servers-per-core 10 --client-cores 2 \
  --out results/shared-core-sweep-new --budget-hours 6
```

The Figure 7 and antagonist-shape sweeps accept these options and retain them
in checkpoint identity and calibration controls. They still vary worker counts
explicitly during screening. This is a different capacity/isolation model
from the dedicated-core experiments: kernel throttling can delay probes,
and shared-core scheduling introduces correlated interference. Functional
success does not establish agreement with the paper.

The first actual WSL smoke trial is retained locally at
`results/shared-core-smoke-90-20261102-021354`. All 90 services in calibration
and measurement had verified `cpu.max=10000 100000` and the expected affinity;
all services were removed afterward. Calibration observed 661 successful
requests, including 348 RIF-1 samples, and estimated 622.88 nominal QPS.
The continuous five-second WRR / five-second Prequal trial retained 3027
requests: 2789 successes and 238 five-second deadline timeouts (234 WRR,
four Prequal). Forty-six measurement backends experienced kernel CPU
throttling. This is functional quota/pinning evidence, not a full Figure 6/7
run or a performance claim; the phases are too short for that interpretation.

## Capacity and timings

Regular Figure 6/7 profiles now use `time_scale: auto`. Reference nominal
throughput is estimated from Figure 6's 5,600 QPS at 75%:
`paper_nominal_qps=5600/.75`, over `paper_servers=100`. This is a Figure 6
anchor, **not an exact published Figure 7 QPS**. Override it explicitly with
`--paper-nominal-qps` and `--paper-servers` when using a different reference.
The common time factor is
`(paper_nominal_qps/paper_servers)/(calibrated_nominal_qps/servers)`.
Thus halving the fleet without changing per-server capacity does not double
timers; packing more backends/core stretches timers according to calibrated
per-server throughput. Calibration bootstraps its duration from expected work
cost and allocation, then measurement uses the observed calibration result.

The factor scales probe expiry, idle probing, probe response timeouts, backend
latency history, HCL response history, YARP cache validity, WRR recomputation
and report validity, report I/O deadlines, request deadlines, antagonist ON/OFF
durations, and phase/warmup/calibration durations. CPU quotas, allocations, burst
capacities, antagonist severity, work CPU cost, pool size, probes/query,
removals/query and reuse rules are unchanged. Physical cgroup quota periods,
OS startup/cleanup safety limits and monitoring cadence are not model timers.
Manifests retain both `reference_settings` and effective `settings`, the time
factor and calibration basis. Existing results are never retroactively scaled.
Use `--time-scale 1` for the older fixed-wall-clock model or an explicit numeric
factor for controlled checks. A ~14x factor stretches a 30-second phase to
~7 minutes; three full Figure 6 ramps can take roughly 6.5 hours.

Both `--wrr-report-ms 0` (new reproduction default) and `--yarp-poll-ms 0`
derive an all-backend polling interval from the **same estimated Prequal
report budget** at the actual per-client offered QPS. For Poisson arrivals at
rate q and idle interval t, the budget is `r_probe*q + q/(exp(q*t)-1)`,
with idle limit `1/t` at q=0. The poll interval is fleet size divided by this
budget. The already-scaled idle interval enters this calculation: derived
intervals are **not scaled again**. Positive fixed intervals are scaled once.
The target is expected sent reports, not a feedback loop forcing equal reply
counts after timeouts. Prequal/Linear/C3 share the same probe rules; Random,
RR and client-local LL variants do not acquire artificial probes.
This is a **time-scaled, budget-matched variant**, not literal fixed-500-ms
YARP. The paper specifies 500 ms for YARP, not WRR's reporting cadence.
The earlier implementation's 500 ms WRR polling could produce
`100*100/.5=20,000` telemetry requests/s; archived results retain that overhead.

Figure 6 defaults to three independent seeded ramps, with fresh backend and
client processes for each and one frozen work calibration. Use
`--repeat-seeds 201 202 203` for explicit seeds, or `--repeats 1` for a single
ramp. Summary/comparison rows retain repeat/seed identity. By default,
`figure6.png` shows the equal-weight mean of aligned per-seed percentiles with
min-max shading, not pooled request quantiles. `--no-combine-seeds` restores
the first-seed main plot and separate per-seed plots.

### One-command monitored Figure 6/7 batch

```sh
# One-time installation/permission setup, as your normal user:
bash experiments/setup_network_monitor.sh

MPLBACKEND=Agg OPENBLAS_NUM_THREADS=1 python -u -m experiments.reproduce_scaled \
  --servers 100 --clients 100 --server-cores 8 \
  --seeds 201 202 203 --out results/scaled-paper-100-monitored-new
```

The script runs Figure 6's three ramps, then Figure 7's nine policies at
70%/90% for each seed (54 trials), without overlapping measurements.
Both use **identical-work backends**, not a 50/50 slow-server cohort:
that heterogeneous experiment belongs to the paper's Figure 9.
The batch's lower-load Figure 6 ramp replaces 65% with **70%** to provide
the requested capture point. Other settings come from the regular profiles,
including the existing Figure 6 headroom adaptation (26.4 s ON / 40 s OFF
before time scaling; not the paper's 26.4 s / 5.6 s).

For each 70% phase only, a helper samples up to 30 **actual** seconds or
100,000 payload-bearing packets at a seeded-random position inside the middle
half of the post-warmup measurement. It runs at low priority on a spare
physical core; auto-fit uses its other-work reservation rather than reserving
another core. Monitoring has nonzero overhead,
so manifests label this a diagnostic, shared-core, time-scaled adaptation.
No capture is scheduled at 90% or other loads. The packet cap can end a
sample early; capture metadata records actual times and kernel drop counts.
Setup installs a restricted, root-owned tcpdump copy with `CAP_NET_RAW`;
the runner itself does not use sudo. TShark is Wireshark's command-line
decoder, not a replacement for its GUI.

After **both** figures finish, offline TShark decoding reconstructs complete
RPCs across TCP segments, removes repeated PDU observations, and writes
request/probe/telemetry graphs and sampled backend routing counts under each
figure's `network-analysis/`. Request CSV diagnostics additionally show pool
occupancy, selected report ages, observed expiry removals and previously-used
selected probes. Reuse is not inferred from packets. Lifetime probe/report
counters include warmup and drain; they are not per-phase rates. Payload-only
captures cannot measure SYN/connection churn, and TCP retransmission
annotations are not application request failures. Missing/failed captures
or decoding errors fail the batch explicitly. `batch.json` records progress.

Work costs are CPU microseconds spent performing real hash computation, drawn
from the existing positive truncated normal distribution. `cost_mean` and
`cost_sd` are the untruncated distribution parameters. Nominal offered load is
fleet allocation divided by its expected positive-truncated mean work cost.
Calibration validates actual CPU work and measures Linear's alpha from the
median server elapsed time of successful requests admitted at RIF 1. This one
alpha is frozen for all Figure 7 policies.

At ten servers the starting profiles use:
ten workers, a 4:1 burst/allocation ratio, and independently exponential
antagonist intervals (reference Figure 6: 26.4 s ON / 5.6 s OFF; Figure 7:
2 s ON / 8 s OFF). Its 10.25 ms virtual work mean is scaled to 2562.5 actual CPU
microseconds because this backend has a quarter-core nominal allocation
instead of the reference's ten workers times 0.1 virtual capacity. This
preserves per-replica nominal throughput, while fitting a physical core's
burst envelope. The runner adjusts nominal QPS using observed CPU per
completion and the sampled work-cost mean; it does not set QPS from alpha.

The initial ten-server Figure 6 run, retained in
`results/figure6-reference-profile`, exhausted capacity for both policies at
high load. The reference profile provides only 1.525 times nominal capacity
on average, less than the final offered load of 1.74. The scaled Figure 6
config therefore uses 40 s mean OFF intervals, retaining the 26.4 s ON mean,
4:1 burst ratio, work distribution and identical conditions for both policies.
Its mean available capacity is 2.807 times nominal. An intermediate 20 s
OFF run is retained as `results/figure6-restart`. This is a documented
single-host profile adjustment, not an exact reproduction of Google's unknown
antagonist workload.

The final Figure 6 run is in `results/figure6-headroom`. WRR p99 rises from
402 ms at 93% to 616 ms at 103%, reaches the five-second deadline at 127%,
and produces 584 errors/s at 174%. Prequal p99 stays between 286 and 414 ms
across the load ramp. With the reference ten-second measurement warmup,
Prequal has zero errors through 157% and two deadline misses at 174%
(0.1/s), not literally zero errors everywhere. Raw timelines also retain
handoff transients: the final WRR phase leaves roughly 1480 requests queued
on one constrained backend; draining this old work takes about 22 seconds.
The continuous experiment deliberately does not reset those queues.

Allocation and burst are physical CPU-seconds per wall second for the whole
backend, not per worker. Work threads share that budget. During independently
seeded antagonist episodes capacity falls to allocation; otherwise capacity
can burst. Antagonist ON and OFF durations are independently sampled. This
models reduced CPU availability by pacing real computation; it does **not**
execute competing antagonist CPU work. CPU charts show only actual work-thread
CPU, divided by nominal allocation. They never add synthetic antagonist usage.

Clients share an absolute monotonic start. Latency and the five-second deadline
start at the scheduled arrival, so delayed client dispatch is not hidden.
RPC timing begins at dispatch; server elapsed latency includes backend queueing;
server service time excludes queueing. The raw CSV retains all these signals.
Dispatch policy identifies late completions across phase boundaries.

## Figures

Figure 6 keeps the servers, antagonist trajectories and clients alive across
nine load levels: 75%, 83%, 93%, 103%, 114%, 127%, 141%, 157%, and 174%.
Each level has WRR followed by Prequal. Its panels show log-scale latency,
absolute errors per second, and measured backend CPU distributions. Phase
summary rows exclude the configured initial warmup of each phase; the timeline
retains transitions. Existing backend backlog intentionally survives a policy
switch.

The paper runs explicitly use `--wrr-weight-mode cpu`: successful backend
QPS divided by measured CPU utilization. The previous adaptive WRR remains
available as `--wrr-weight-mode latency`: its weights depend on success
fraction divided by observed latency. Both use the same smooth WRR scheduler.
The latency-based variant is useful for comparison but is not the paper's WRR.

The original Figure 7 profile uses all nine policies at 70% and 90%, with Q_RIF=0.75. Each trial
starts fresh backends and clients. Matched seeds reproduce the workload and
antagonist paths, but all policies remain subject to actual OS scheduling.
Trial order is shuffled deterministically. The figure displays p90 and p99,
with a 1.25-second display ceiling and a five-second actual deadline. A finite
value above the display ceiling is labelled with its value, not `TO`.
Rendering follows the paper's layout: horizontal policy-colored bars grouped
by load, a top latency axis in milliseconds, dark p90/light p99 segments, and
a bottom policy legend. Figure 6 uses microsecond latency ticks, elapsed
minute:second time axes, gray WRR phases, and a yellow-to-red CPU histogram
with a sample-count colorbar. Its CPU axis retains the full measured range
rather than hiding values above the paper's 250% display.
CPU histogram bins span one second and five percentage points of allocation;
occupied bins start at bright yellow, while empty bins remain transparent.
Repeats, when requested, retain separate summary rows and plot mean per-repeat
quantiles rather than pooling away variability.

The measured Figure 7 run is in `results/figure7`. All 18 trials completed
without request failures. These are one-repeat results, not confidence bounds:

| Policy | p90 / p99 at 70% (ms) | p90 / p99 at 90% (ms) |
|---|---:|---:|
| Random | 152.8 / 312.9 | 177.2 / 367.0 |
| RR | 145.4 / 304.7 | 159.8 / 324.2 |
| WRR | 148.3 / 304.0 | 162.2 / 321.3 |
| LL | 113.7 / 286.4 | 109.2 / 286.8 |
| LL-Po2C | 118.2 / 288.2 | 123.8 / 293.5 |
| YARP-Po2C | 135.0 / 324.2 | 167.6 / 413.9 |
| Linear | 84.8 / 250.7 | 87.3 / 272.6 |
| C3 | 85.4 / 252.0 | 85.2 / 256.5 |
| Prequal | 89.5 / 262.8 | 86.4 / 258.3 |

C3 and Prequal remain near the best observed tails, but this is not an exact
reproduction of the paper's ranking. Linear wins at 70%, and YARP-Po2C is
slower than LL-Po2C here. The smaller fleet, scaled pool, modeled interference,
and shared host differ from the paper. Do not infer the paper's claimed
3-8% Prequal advantage from these single-repeat results.

The raw timing distinction also matters for C3: its inverse-service estimate
uses server service elapsed time, excluding queueing.
Its response EWMA uses client RPC time. Prequal's probe latency remains server
application elapsed time including queueing; the three values are not swapped.

All failed requests, including timeouts and dispatch drops, count in errors.
Displayed tail distributions assign failed observations the five-second
deadline penalty, rather than silently computing success-only percentiles.
`*_censored` indicates a quantile dominated by these failed observations.
Raw error statuses distinguish actual deadline expirations from other failures.

The original ten-server configuration uses a pool of four, not the paper's pool
of sixteen on a hundred-server fleet. This keeps the reuse formula's denominator
positive; age, selected-probe reuse, and per-query oldest/worst removal remain
enabled. The runner rejects incompatible scaled pool sizes.

These are scaled single-host experiments, not Google's physical-machine
testbed. Numerical agreement and a particular policy ranking are not assumed.
Change durations for statistical confidence; do not choose seeds, discard
failed samples, or alter one policy's conditions to manufacture the desired
ranking. Keep raw unsuccessful experiments alongside later investigations.

### Calibrated Figure 7 profile

The separate `selection_rules_calibrated.yaml` applies calibrated parameters
without changing Figure 6 or the original Figure 7 profile. This is a separate
candidate configuration, not evidence that the current real-process
implementation already reproduces the paper's qualitative ordering.

The recovered settings are Q_RIF=0.50, Linear lambda=0.10, a measured RIF=1 alpha,
and disjoint evaluation seeds 201-203. The older multiplicative antagonist
uses an 8x slowdown, 2 s mean ON / 8 s mean OFF. In this scaled backend that
means 0.125 core while ON, below the nominal 0.25-core allocation; average
available capacity is 3.3 times allocation. CPU counters still measure only
actual computation. The default multiplier of zero retains the protected
allocation floor used by the accepted Figure 6 profile.

The archived run used ten servers and ten clients, rather than the paper's
100-by-100 fleet. Its six-entry pool fits our reuse formula.
Server latency history is 300 ms;
each trial has 5 s warmup followed by 30 s measurement. The alpha calibration
uses 5% load, then freezes alpha across all policies and repeats.
Linear lambda=0.10 is the older optimized variant, not the paper's 0.50
baseline or the archive's separate alpha-normalized 0.6958 diagnostic.
Charts identify the calibrated parameters explicitly.

### Linear lambda sweep versus the paper's Appendix A

The paper's Appendix A sweeps 13 lambda values (0 to 1 in steps of 0.1, finer
above 0.7) with a fixed alpha of 75 ms. Our sweep (`LAMBDAS` in
`experiments/sweep_figure7.py`) has 6 values: 0, 0.1, 0.25, 0.5, 0.75, 1. Both
include the latency-only (0) and RIF-only (1) endpoints and use the same score,
(1-lambda)*latency + lambda*alpha*RIF. Our alpha is measured per fleet (median
latency at RIF=1) instead of fixed at 75 ms, because our fleet has different
service times. This is therefore a coarser sweep with a calibrated alpha, not a
replication of the appendix sweep. A full replication would use the paper's 13
lambda values with alpha fixed at 75 ms.

#### Appendix A style run (IITH AI server, 2026-11-05)

Run to follow the appendix setup: 10 servers, 5 of them 2x slower (`--slow-servers 5
--slow-multiplier 2`), no antagonist, 94% offered load, 10 clients, three seeds
(201 alone; 202 and 203 run in parallel afterwards), 5 s warmup and a 56 to 64 s
phase, about 93 s per run. Linear alpha was calibrated at 5% load per run (46 to 53
ms, the same order as the paper's 75 ms; the runner has no fixed-alpha option, so
alpha is not exactly 75 ms). 13 lambda values: 0, 0.1 to 0.9 in 0.1 steps, 0.95,
0.975, 1 (the finer points above 0.9 are our choice; the paper only says finer above
0.7). Prequal ran with Q_RIF=0.84 on the same fleet. Zero failures in every run. All
three seeds are reported. Raw output: `results/server-linear-lambda*/` (not
tracked); script `experiments/plot_linear_lambda.py`. The seed 201 run used
a slightly different time scale than 202 and 203 (1.83x against about 1.6x), so
absolute latencies differ a little between seeds.

![Linear lambda sweep](../figures/linear-lambda-sweep.png)

| lambda | p50 mean (ms) | p99 mean (ms) | p99 seed 201 | seed 202 | seed 203 |
|---|---|---|---|---|---|
| 0 (latency only) | 48.2 | 641.3 | 512 | 626 | 786 |
| 0.1 | 44.1 | 385.4 | 350 | 370 | 436 |
| 0.2 | 43.6 | 341.0 | 319 | 320 | 384 |
| 0.3 | 44.3 | 320.3 | 300 | 291 | 370 |
| 0.4 | 45.1 | 315.6 | 286 | 299 | 362 |
| 0.5 | 45.7 | 317.3 | 287 | 307 | 359 |
| 0.6 | 46.3 | 316.7 | 300 | 286 | 364 |
| 0.7 | 46.9 | 323.1 | 293 | 308 | 368 |
| 0.8 | 47.1 | 345.1 | 311 | 338 | 386 |
| 0.9 | 47.3 | 357.9 | 326 | 348 | 400 |
| 0.95 | 47.5 | 360.3 | 318 | 355 | 408 |
| 0.975 | 47.4 | 365.9 | 339 | 356 | 402 |
| 1 (RIF only) | 48.5 | 376.1 | 337 | 364 | 427 |
| Prequal (HCL, Q_RIF=0.84) | 44.1 | 329.9 | 296 | 308 | 386 |

Reading, over three seeds: latency-only Linear is clearly worst (p99 641 ms). Mixes
with lambda of 0.3 to 0.7 give p99 of about 316 to 323 ms and RIF-only gives 376 ms;
in every seed RIF-only is above the lambda 0.4 to 0.6 mixes, so the mixes beating
RIF-only is not seed noise in this setup. Prequal (330 ms) is about 12% below
RIF-only in every seed and statistically level with the best mixes (the seed spread
is 296 to 386 ms). So we reproduce "latency-only is worst" and "Prequal beats
RIF-only", but not the paper's claim that RIF-only beats the linear mixes: at
N=10 with calibrated alpha the best lambda is interior (0.3 to 0.7). We have not
tested whether the fleet size, the alpha value (46 to 53 ms against 75 ms) or the
short phase explains the difference.

Follow-up tests of those three explanations (p99 in ms; baseline is the run above,
same seeds where two are shown; all runs 0 failures):

| Test | Linear lambda=0.5 | Linear RIF-only | Prequal |
|---|---|---|---|
| Baseline N=10, calibrated alpha (seeds 201 / 202) | 287 / 307 | 337 / 364 | 296 / 308 |
| Fixed alpha = 75 ms, N=10 (201 / 202) | 305 / 310 | 350 / 393 | not affected |
| Phase 150 s instead of about 60 s, N=10 (201 / 202) | 334 / 322 | 395 / 393 | 354 / 338 |
| N=18 fleet, 2 servers per core, 9 slow (201) | 146 | 199 | 141 |

In every variant the lambda=0.5 mix stays below RIF-only (by 13 to 25%) and Prequal
stays below RIF-only, so the difference from the paper is not explained by the
calibrated alpha, the short phase or a larger fleet up to 18 servers. N=20 and
above does not fit on the 10 physical cores we have; N=100 is the paper's size and
was not tested for this sweep. The runner option `--linear-alpha-us` fixes alpha
for the first test. Raw output: `results/server-linear-why/` and
`results/wsl-linear-why/` (not tracked).

### Staged parameter sweep

```sh
MPLBACKEND=Agg python -m experiments.sweep_figure7 \
  --out results/figure7-sweep --budget-hours 6
# Or choose a fleet size; all size-dependent search settings follow it:
MPLBACKEND=Agg python -m experiments.sweep_figure7 \
  --servers 9 --out results/figure7-sweep-nine --budget-hours 6
# Resume after interruption with the same committed implementation:
MPLBACKEND=Agg python -m experiments.sweep_figure7 \
  --out results/figure7-sweep --budget-hours 6 --resume
```

The sequential sweep uses the same topology-sized placement as regular runs.
`--servers N` overrides detection; `--config PATH` selects a starting profile.
It screens 1x/2x/4x the starting client count and 1/2/the starting worker count
per server (10/20/40 clients and 1/2/10 workers at N=10 with default settings).
Pool sizes target 20/40/60/80% of the actual fleet. Probes/query and removal
rates remain independent search axes, with probe counts capped at N; invalid
combinations are excluded and rounded duplicates removed in both screening
and randomized interactions. The ten-server grid is unchanged.
The antagonist-shape sweep also inherits the resolved layout and accepts
`--servers N`.
It then varies retained pool size independently of probes/query and removals,
Q_RIF, Linear lambda, probe expiry, offered load, antagonist severity, duty
cycle, and episode length. Pool/rate pairs must satisfy the actual positive
reuse denominator; for example, pool=6 with two probes/query uses removal=.25,
not the incompatible removal=1. The HCL threshold comes from recent raw probe
history, not a forced hot/cold partition of the current pool.

The sweep checkpoint records the resolved starting settings and fleet. Resume
reuses the recorded server count rather than expanding when more cores become
available, and rejects changed workload/layout settings or insufficient cores.
Changed server/client CPU pinning is also rejected to avoid reusing calibration
on different cores.
Cells use the saved settings, not a freshly reread config. Legacy checkpoints
without layout settings require a new output directory; never overwrite old
results to resume under this implementation.

Screening uses seed 301 and 15-second trials with three seconds of warmup.
It first selects common pool settings by the worst pooled policy tail, then
optimizes Q_RIF for Prequal and lambda for Linear separately. Later environment
screening ranks the worst Prequal/comparator p99 ratio across both loads.
This is explicitly an exploratory search for a separating workload, not
unbiased evidence of the paper's ranking. Low/high-load diagnostics include
50%, 110%, and 130% without changing the final Figure 7 loads.

Up to 65% of the six-hour active-time budget goes to screening. The remaining
time is reserved for confirmation of two selected profiles on unused seeds
401-403, all nine policies, and 70%/90% load. Confirmation trials last 55 seconds
with five seconds of warmup. The main panels retain the paper's Linear
lambda=.5; optimized Linear is checked separately after both panels finish.
Incomplete or failed cells are retained and explicitly marked, never treated
as successful measurements. Resume preserves the total elapsed budget.

`sweep.json` is the restart checkpoint and `screen.csv` includes every attempted
cell, its parameters, measured errors/tails, successful-request mean server
queueing, total probe frames, and measured client CPU seconds. Client CPU spans
startup, requests and drain; dividing it by recorded client wall time gives
logical-CPU equivalents, not independent physical cores. The existing p99
scheduled-to-dispatch delay reveals an overloaded client core. Calibrations are
reused only within identical server/client counts, worker counts, allocation,
burst, work distribution, calibration load, and server history settings.
No fake network/probe delay is added.

### Completed staged sweep

`results/figure7-sweep` retains the checkpoint, screening table and two held-out
panels. The run finished in 5.22 hours: 618 screening trials and 108 confirmation
trials, with no failed experiment processes. Requests still experienced real
timeouts; successful trial execution does not mean every request succeeded.

The fresh-seed results did not establish the paper's ranking. Profile 1 used
40 clients, ten workers, six probes/query, Q_RIF=.25 and a 16x antagonist with
8 s mean ON / 2 s mean OFF. Every policy's mean p99 reached the five-second
deadline at both loads. Profile 2 used 20 clients, ten workers, three
probes/query, Q_RIF=.5 and an 8x antagonist with the same episode means:

| Policy | Mean p99 at 70% (ms) | Mean p99 at 90% (ms) |
|---|---:|---:|
| LL | 2005 | 3691 |
| LL-Po2C | 3190 | 5000 |
| YARP-Po2C | 3497 | 5000 |
| Linear | 1972 | 4088 |
| C3 | 1920 | 4285 |
| Prequal | 2009 | 3982 |

These are means of three per-repeat quantiles, not pooled quantiles. Profile 2
Prequal had no measured failures at 70% and 47 at 90%; LL had none at either
load. The short screening objective can favor ties at the timeout ceiling, so
the selected profiles are not demonstrated improvements over the earlier
2 s ON / 8 s OFF calibrated run. Long antagonist episodes also make short
screening windows unreliable. Preserve these unsuccessful confirmations
rather than presenting their selected training ratios as a reproduction.

YARP in this sweep still used the literal 500 ms polling interval. The next
comparison must match its estimated probe budget to Prequal's at our fleet
size, while retaining the fixed-interval results as a labelled baseline.

### Budget-matched YARP polling

New experiment runs default to `--yarp-poll-ms 0`: estimate Prequal's probes
per second for this client, then set the full-fleet polling interval to
`servers / estimated_probes_per_second` seconds. The client already receives
aggregate QPS divided by client count, so changing server count, client count,
offered load or `r_probe` changes the interval automatically. Pool size and
removal rate do not directly change the number of probes issued per query.

The estimate includes query-driven probes and idle probes. For Poisson arrivals
at rate `q`, with idle interval `I` seconds, the expected extra idle rate is
`q / (exp(q*I)-1)`; at zero QPS it is `1/I`. Disabling idle probing removes this
term. These are expected rates, not a promise of identical finite-run counts.
The offered load, not observed completion throughput, controls the estimate.
The generator refreshes the budget during ramp changes and policy switches;
the selector still only reads cached server RIF and never performs network I/O.

Use `--yarp-poll-ms 500 --time-scale 1` for the literal-paper fixed-interval baseline. Direct
client invocations retain that fixed default for backward compatibility.
The reproduction runner now budget-matches WRR too; direct client invocations
retain their separate 500 ms telemetry default. Logs include received
and failed probe counts. Slow RPCs or a saturated client can prevent the poller
from achieving its requested rate; compare actual counters rather than
assuming the nominal budgets matched. Initial full-round polling, idle time,
drain and random arrival counts also cause small finite-run differences.

A ten-server/ten-client smoke comparison measured 14,450 YARP versus 14,308
Prequal probes at 70%, and 18,490 versus 18,263 at 90%: differences of 1.0%
and 1.2%. All sent probes received replies; Prequal recorded one additional
failed attempt at 70%. These short runs verify traffic, not latency rankings.

### Completed budget-matched comparison

`results/figure7-yarp-budget-matched` contains the complete nine-policy Figure 7
panel, 55-second trials with five-second warmup, and seeds 401-403. It uses ten
servers and ten clients, pool six, three probes/query, Q_RIF=.5, Linear
lambda=.5, and the earlier 8x antagonist with 2 s mean ON / 8 s mean OFF.
`results/figure7-yarp-fixed-control` repeats YARP alone with the same seeds,
workload and frozen calibration, but the original 500 ms polling interval.
All 60 trials completed without measured request failures.

| Policy | Mean p99 at 70% (ms) | Mean p99 at 90% (ms) |
|---|---:|---:|
| Random | 1671 | 2769 |
| RR | 1916 | 2809 |
| WRR | 1692 | 2855 |
| LL | 510 | 492 |
| LL-Po2C | 546 | 561 |
| YARP, matched budget | 481 | 474 |
| YARP, fixed 500 ms | 719 | 830 |
| Linear | 393 | 371 |
| C3 | 408 | 411 |
| Prequal | 408 | 404 |

Matching YARP's budget reduced its mean p99 by 33% at 70% and 43% at 90%.
It now beats LL-Po2C at both loads, resolving that earlier qualitative
disagreement. Linear still leads and LL-Po2C still trails LL: this is not a
complete reproduction of the paper's ranking or evidence of a consistent
3-8% Prequal advantage.

`probe-budget.csv` preserves per-seed counters. Matched YARP/Prequal sent ratios
range from .9894 to 1.0065, within 1.1% of equality, with no failed probe attempts.
The saved client version sampled sent counters just before shutdown and reply
counters just after shutdown, so a few rows have slightly more replies than
the earlier sent snapshot. These original observations are retained. New runs
sample both counters after stopping the poller.

Linear's latest lambda=.5 score follows the paper's equal weighting of cached
latency and alpha-scaled cached RIF. It shares the same asynchronous manager
and bounded, expiring, reused probe pool as Prequal, not a live fleet-wide
load oracle. Homogeneous backend work and cheap local communication may make
a linear predictor effective, but these results do not isolate that cause.
The ten-server fleet and six-entry pool also differ from the paper's testbed.

### Antagonist shapes

The original `--antagonist-pattern exponential` remains the default. It draws
independent exponential ON/OFF durations on each backend. New optional shapes
are `periodic` (fixed ON/OFF), `taper` (abrupt peak interference followed by
linear recovery), `ramp` (linear rise and fall), and `poisson` (independent
Poisson-arrival, fixed-length bursts). Periodic shapes use a seeded independent
starting phase. Overlapping Poisson bursts extend the constrained episode;
they never reduce capacity below the configured constrained level.

For exponential and periodic shapes, mean interference fraction is
`ON/(ON+OFF)`. Taper and ramp have half that mean at the same durations.
For Poisson, ON is burst length and OFF is mean interarrival time, giving
fraction `1-exp(-ON/OFF)`. Thus equal parameter values do not imply equal
average interference. The runner records the correct expected capacity for
each shape. All shapes continue to pace actual CPU work inside each server;
none starts competing busy-loop threads or a separate executable.

Run the bounded shape comparison with:

```sh
MPLBACKEND=Agg python -m experiments.sweep_antagonist \
  --out results/antagonist-shape-sweep --budget-hours 6
```

It compares all five shapes at two-second and ten-second reference time
scales, ten servers/ten clients, severity eight, and approximately equal
expected capacity (3.3 times allocation). Taper and ramp double their active
duration, and Poisson adjusts its arrival gap, to match the reference's
20% mean interference fraction without changing peak severity.
Seed 501 screens all six load-aware policies at 70%/90%, with 60/90-second
trials and ten-second warmup. Pool six, three probes/query, Q_RIF=.5, Linear
lambda=.5 and budget-matched YARP are fixed across shapes.

The sweep confirms one screened profile from each time scale on fresh seeds
601-603, all nine policies, with 90-second trials. It only promotes complete
six-policy comparisons with less than 1% failed requests and finite p99 below
the deadline, avoiding the earlier timeout-ceiling ties. Screening still
selects by exploratory Prequal/comparator ratios; only held-out results
support comparative claims. The six-hour limit can leave incomplete cells or
panels, which are explicitly reported and retained.

`capacity.csv` reports expected capacity, sampled available capacity, actual
work-thread CPU, backend RIF p99 and probe counters. Available capacity is
sampled at the existing 250 ms backend telemetry interval, so short periodic
pulses can alias; do not treat that sampled average as an exact integral.
Finite random episodes can also differ from their stationary mean.
`screen.csv`, the restart checkpoint and raw logs retain every attempted cell.
Use `--resume` with the same committed implementation after interruption.

The completed run in `results/antagonist-shape-sweep` took 5.408 hours:
120 screening trials and 108 fresh-seed confirmation trials, all completed
without request failures. All five shapes and both time scales were screened.
The selected profiles were the two-second triangular ramp and ten-second
exponential ON/OFF. Confirmation mean p99 values over seeds 601-603 are:

| Policy | Ramp 70% / 90% (ms) | Exponential 70% / 90% (ms) |
|---|---:|---:|
| Random | 241.6 / 242.1 | 1709.3 / 2935.4 |
| RR | 239.9 / 242.2 | 1763.7 / 2824.3 |
| WRR | 240.6 / 240.9 | 1591.0 / 2715.7 |
| LL | 235.5 / 232.3 | 506.8 / 495.5 |
| LL-Po2C | 236.9 / 236.2 | 554.7 / 576.5 |
| YARP, matched budget | 231.1 / 231.3 | 480.7 / 479.4 |
| Linear | 225.6 / 221.4 | 392.5 / 380.5 |
| C3 | 225.3 / 221.9 | 409.5 / 416.2 |
| Prequal | 225.8 / 224.1 | 407.5 / 402.2 |

Ramp interference compresses the policy differences; it does not produce the
paper's ranking. Linear still has lower mean p99 than Prequal at both loads,
and LL beats LL-Po2C in both held-out profiles. Three-seed means alone do not
establish significance for the small ramp differences. Across all trials,
sampled available capacity ranged from 3.186 to 3.338 allocations, versus
3.3 expected, and actual work CPU ranged from .665 to .879 allocations.
There were three failed probe attempts, one in confirmation; request failures
were zero. Confirmation YARP/Prequal sent-probe ratios were .99946-1.00707.
The checkpoint, capacity table, complete screening table and both held-out
panels are preserved; unconfirmed shapes have screening evidence only.

For comparison across all shapes, the ten-second-reference screening results
(seed 501 only, not held-out confirmation) gave:

| Shape | Prequal p99 70% / 90% (ms) | Linear p99 70% / 90% (ms) |
|---|---:|---:|
| Exponential ON/OFF | 388.2 / 389.0 | 382.7 / 367.7 |
| Periodic ON/OFF | 394.0 / 383.2 | 364.0 / 345.9 |
| Taper | 215.9 / 207.3 | 205.3 / 195.3 |
| Triangular ramp | 205.4 / 198.5 | 194.8 / 186.0 |
| Poisson bursts | 442.2 / 435.7 | 412.6 / 398.7 |

Equal average lost capacity does not imply equal queueing: longer flat
constrained episodes produce different tails from gradual changes. These
single-seed screens do not establish significant pairwise differences.

### LL versus LL-Po2C client-count experiment

After the current sweeps finish, compare LL and LL-Po2C with ten servers and
10, 25, 50 and 100 independent logical clients. At each of the existing
70% and 90% load levels, hold aggregate offered QPS constant across client
counts and policies: each logical client receives aggregate QPS divided by
the number of logical clients. Freeze one capacity calibration for the batch.
Keep request sizes, ten workers/server, CPU placement, aggregate server
capacity and the baseline exponential antagonist (severity eight, mean
2 s ON / 8 s OFF) unchanged. Use matched server seeds and antagonist parameters
across policies, with three independent repeats and 90-second measurement
windows after ten-second warmup.

Keep the client process count fixed at ten, sharing the existing client CPUs,
by hosting independent logical clients within each process. Each logical
client must own its policy, outstanding-request counters, tie-breaking state
and random stream; completion and timeout updates must reach the originating
logical client. Increasing logical clients must not increase total offered
load or share load-balancer state.

Preserve per-server request shares, successful throughput, p99 latency,
timeouts and dispatch delay. Record timestamped routing decisions with logical
client identity, selected server, local outstanding count and minimum-count
ties. Count distinct clients choosing each server within 1, 5 and 10 ms bins
to expose correlated choices. Pair selected-server local counts at dispatch
with actual server RIF at admission; these are different observation times,
not an instantaneous global-state comparison. Inspect cold-start, cyclic
LL tie-breaking and LL-Po2C sampled-pair ties without changing either policy.
Use existing request/response instrumentation where possible; diagnostics
must not introduce decision-time probes or shared routing state.

The driver now implements this matrix:

```sh
MPLBACKEND=Agg python -m experiments.compare_ll_clients --out results/ll-client-count
```

It shuffles all 48 cells, freezes a single ten-client calibration, and retains
per-cell manifests and raw request/server observations. `summary.csv` includes
client CPU, dispatch delay, successful completions/second, deadline-penalized
p99, selected local counts and admission RIF quantiles. The RIF gap subtracts
`local_count + 1`, because admission RIF includes the new query but the
selection-time local count does not. This gap is not a simultaneous-state
measurement. `server-distribution.csv` preserves per-server request shares,
`logical-clients.csv` includes each client's first server, and `coincidences.csv`
contains histograms of distinct logical clients choosing each server within
aligned 1/5/10 ms dispatch-time bins, including empty bins.

Optional routing diagnostics record the candidates and counts actually used
by each selection, rather than taking a later snapshot or drawing another
pair. The analysis checks LL's existing circular-nearest tie rule and Po2C's
distinct sampled pair without changing their decisions or RNG streams.
Each process shares its existing query event loop/connections across its
logical clients, but sends and completions update only the owning client's
router. The process-level Poisson stream is independently marked by logical
client identity, preserving the total arrival/cost streams for unchanged
process rates and seeds when multiplexing changes. The 25-client layout uses
two or three clients per process, with process QPS proportional to that count;
aggregate expected QPS remains fixed, but traces across client counts need not
be identical. Server/client timestamps are retained: equal antagonist seeds
do not eliminate process-start timing jitter. No selection-time network
requests are added.

Report client CPU and dispatch delay so generator saturation is not mistaken
for a policy effect. The default windows are 90 seconds of measurement after
ten seconds of warmup; no results are claimed until the batch completes.

The completed batch in `results/ll-client-count` contains all 48 trials,
seeds 701-703, with zero request failures and zero selection-diagnostic
violations. One frozen calibration gave nominal capacity 606.318 QPS
(alpha 41.097 ms, 633 RIF-1 samples); offered QPS was therefore 424.423 or
545.687 for every client count at the corresponding load. Do not compare
absolute latencies directly with batches using a different calibration.

| Logical clients | LL p99 70% / 90% (ms) | LL-Po2C p99 70% / 90% (ms) |
|---|---:|---:|
| 10 | 525.2 / 518.4 | 563.5 / 583.2 |
| 25 | 692.1 / 688.1 | 624.7 / 731.0 |
| 50 | 1198.1 / 1180.8 | 753.7 / 962.3 |
| 100 | 2085.4 / 2082.8 | 911.1 / 1269.6 |

These are three-seed mean p99 values. LL-Po2C overtakes LL at both loads with
50/100 logical clients; at 25 clients the direction depends on load. The
diagnostics identify an important implementation-specific contributor: every
LL logical client initially selects server zero, and its existing
circular-nearest tie rule increasingly concentrates traffic on servers zero
and one as client-local counts become sparse. Their combined mean share rises
from 31.1% at ten clients to 72.2% at 100; Po2C remains close to 10% per server.
LL's selected local RIF p99 is zero at every client count, while actual
admission RIF p99 grows from nine at ten clients to 82-89 at 100.

The fraction of all one-millisecond server/time bins containing choices from
at least two distinct clients grows from .128% to .366% for LL, versus .106%
to .117% for Po2C. Client CPU stays below .10 logical-core equivalents and
dispatch p99 stays below 0.46 ms. Thus generator saturation is not supported
as the explanation here. These results concern the current LL tie rule and
initialization, not a proof that every full-scan least-loaded implementation
must lose as client count increases. Neither rule was modified for this batch.

### LL tie controls

The approved LL tie controls use `least_loaded_cyclic` (strictly forward cyclic
ties, independently seeded initial offsets), `least_loaded_random` (uniform
among all minimum-RIF ties), and unchanged `ll_po2c`. The historical
`least_loaded` bidirectional rule and its results are not overwritten.
Initial cyclic offsets are recorded as `initial_previous_server` alongside
the first destination. Selection diagnostics do not draw additional randomness.

```sh
MPLBACKEND=Agg python -u -m experiments.compare_ll_clients \
  --out results/ll-tie-controls --tie-controls \
  --calibration-from results/ll-client-count/comparison.json
```

This is 72 trials: three rules, four logical-client counts (10/25/50/100),
two loads (.7/.9), and three seeds (701-703), each with 10-second warmup and
90-second measurement. It reuses nominal capacity 606.3184712146715 QPS and
alpha 41097 us, without calibration. Aggregate QPS stays fixed at
424.42292985027 and 545.68662409320. Ten client processes, ten backends, ten
workers per backend, work distribution, CPU placement, and antagonist settings
match the original comparison. Both supplemental correction flags are explicitly
off: changing the server model would confound this tie-rule comparison.
Fresh Po2C controls expose session drift. Run this batch only after supplemental
CPU experiments finish; never overlap their load.

The batch in `results/ll-tie-controls` is complete: all 72 trials, zero request
failures, zero selection-rule violations, and exactly the original frozen
calibration. `ll-tie-controls.png`/`.svg` show individual seeds and three-seed
mean p99. Raw observations remain local; checkpoint and aggregate CSVs retain
request shares, initial offsets, local/admission RIF and coincidence counts.

| Logical clients | Forward-cyclic p99 70% / 90% (ms) | Random-tie p99 70% / 90% (ms) | LL-Po2C p99 70% / 90% (ms) |
|---|---:|---:|---:|
| 10 | 523.4 / 507.3 | 511.4 / 504.1 | 536.6 / 549.0 |
| 25 | 675.8 / 732.1 | 578.0 / 607.6 | 592.0 / 702.7 |
| 50 | 942.8 / 1129.9 | 673.8 / 828.1 | 698.0 / 871.8 |
| 100 | 1203.1 / 1755.2 | 800.6 / 1161.5 | 811.3 / 1160.5 |

Random ties remove the earlier large LL-versus-Po2C gap; at 100 clients/90%
they are effectively tied in these point estimates. Three seeds do not
establish that small differences are significant. Forward-cyclic LL also
avoids the historical server-zero/one concentration, but still has worse
tails as client count rises. Aggregate fairness alone therefore does not
explain the rankings: across all configurations, the three-seed mean share
of each trial's busiest server is at most 11.1%.

For both full-scan LL variants, selected local RIF p99 remains zero. At
100 clients/90%, actual admission RIF p99 averages 71 for cyclic, 42.7 for
random ties, and 43 for Po2C. Local counters therefore still miss substantial
server-side outstanding work. The simple 1 ms coincidence metric does not
explain cyclic's loss: the fraction of all server/time bins containing two
or more distinct clients is .140%/.150%/.145% respectively in that setting.
Longer-timescale causal synchronization has not been established.

Successful completion rates track the frozen offered load. Across all trials,
dispatch p99 is at most .37 ms and client CPU below .086 core equivalents;
generator saturation is not supported. Fresh Po2C mean p99 values are roughly
4-11% lower than the historical controls despite matching settings, so do not
attribute every cross-session improvement to the new tie rules. These results
remain measurements of the historical backend model, not the corrected
supplemental model or proof of the paper's policy ordering.

### Local LL power-of-d sweep

The opt-in policies `ll_po1c` through `ll_po10c` sample d distinct healthy
servers uniformly, then select the minimum client-local outstanding count,
breaking ties uniformly at random. The existing `ll_po2c` sampling and tie RNG
stream is preserved. If fewer than d servers are healthy, use all healthy
servers. These names do not change the default nine-policy Figure 7 matrix.

At d=1 this is uniform random routing; at d=N it has the same selection
distribution as full-scan random-tie LL, not cyclic LL. These endpoints need
not produce identical seeded decision sequences to their separately named
implementations. All d values use client-local counters, not server-wide queue
measurements, and do not send probes.

```sh
MPLBACKEND=Agg python -u -m experiments.compare_ll_clients \
  --out results/ll-candidates --candidate-counts 1 2 3 4 5 6 7 8 9 10 \
  --calibration-from results/ll-client-count/comparison.json
```

Candidate-sweep mode defaults to 10, 20, 50 and 100 logical clients, ten fixed
client processes, ten servers and ten workers per server. It retains loads
.7/.9, seeds 701-703, ten-second warmup and 90-second measurement. This is
240 independent trials, shuffled deterministically, requiring at least
6 hours 40 minutes of phase time plus startup, draining and analysis.
The original nominal capacity 606.3184712146715 QPS and alpha 41097 us are
reused without recalibration. Offered QPS remains 424.42292985027 or
545.68662409320 regardless of client count or d. Arrival/work distributions,
placement, antagonist settings and historical backend flags match the earlier
LL comparison. No CPU-target retuning is performed between candidate counts.

Append `--resume` with the same source commit and arguments to continue.
The checkpoint is saved after every cell; completed cells are not repeated.
Changing candidate counts, client counts, calibration path, timing, seeds or
loads rejects resume. Incomplete trial directories remain available for
inspection instead of being silently overwritten. Do not overlap this batch
with other CPU experiments or change/build the measured source while it runs.

After completion, `ll-candidates-load0.7` and `ll-candidates-load0.9` PNG/SVG
charts each contain one panel per client count: x is candidate count, and
the four lines show p50, p90, p99 and p99.9 latency. Lines average per-seed
quantiles; dots show individual seeds. A cross marks a point where at least
one trial's quantile is timeout-limited. Failed requests retain the existing
five-second penalty; they are not dropped to improve a curve.
`summary.csv` includes candidate count, successful throughput, failures,
dispatch delay, client CPU and local/admission RIF. Existing per-server shares,
logical-client and coincidence tables are also retained. Diagnostics verify
the distinct sampled set, its size and selection of its actual minimum.

This tests whether additional local choices improve latency in this workload,
not the mathematical power-of-two theorem. That theorem's assumptions need
not hold with partial client-local state, variable work and antagonist load.
Candidate count is the number of RIF counters compared; the implementation
still scans health state and constructs a sampling index vector, so this is
not an isolated benchmark of O(1) versus O(N) total selection CPU cost.
No monotonic improvement, d=2 optimum or statistical significance is assumed.

The completed `results/ll-candidates` batch contains all 240 trials, with zero
selection violations. Twelve requests timed out, all in d=1, 50 clients,
90% load, seed 702; these outcomes remain in the capped latency metrics.
The source was frozen at `03f9390` throughout measurement. The following
three-seed mean p99 values illustrate the dominant first-to-second-choice
improvement; the charts retain every d and all four quantiles.

| Clients | Load | d=1 p99 (ms) | d=2 p99 (ms) | d=10 p99 (ms) |
|---|---:|---:|---:|---:|
| 10 | 70% | 1418.0 | 550.1 | 508.9 |
| 10 | 90% | 2120.5 | 560.3 | 534.7 |
| 20 | 70% | 1470.5 | 568.3 | 564.6 |
| 20 | 90% | 2269.9 | 645.2 | 579.7 |
| 50 | 70% | 1501.6 | 698.8 | 677.6 |
| 50 | 90% | 2321.7 | 919.2 | 818.4 |
| 100 | 70% | 1353.2 | 828.8 | 846.9 |
| 100 | 90% | 2152.0 | 1159.6 | 1088.7 |

Two choices reduce mean p99 by approximately 39-74% relative to one in these
settings. Additional choices generally have much smaller effects; the lowest
tested mean is not consistently at d=2 or d=10. Three seeds do not establish
significance of small differences. These are client-local decisions on the
historical antagonist/backend profile, not an idealized supermarket-model
proof or results from the distinct stale-information profile below.

### Stale server-RIF information versus local choices

The separate `experiments/configs/stale_info_sweep.yaml` profile gives each of
ten pinned backend processes one worker and one full core of allocation/burst
capacity. Work remains the existing positive-truncated normal CPU-hash workload
(mean/sd parameters 2562.5 us). ON and OFF both permit one core, isolating cache
effects before adding antagonist dynamics. Persistent TCP RPC, probe handling
outside the work queue, ten client processes, physical-core placement, bounded
child cleanup and five-second request deadlines are unchanged.
This is a new queueing sensitivity experiment, not a change to accepted figures.
The single full-core worker uses the existing non-reservation path
(`work_conserving: false`): its available rate is always one, so no fractional
CPU sleeps are needed. The aggregate reservation path's per-slice timer overhead
otherwise limits one-worker throughput even at rate one. The initial
`results/smoke-stale-info` smoke preserves this diagnostic; it is not an
85%-utilization measurement or a full experiment result.

```sh
MPLBACKEND=Agg python -u -m experiments.stale_info_sweep \
  --out results/stale_info_sweep
MPLBACKEND=Agg python -m experiments.plot_stale_info \
  --out results/stale_info_sweep
```

Default logical clients are ten; `--clients 10 20 50 100` extends the matrix
without changing total offered QPS. The runner calibrates actual CPU/query once,
then freezes 85% of nominal work capacity for every policy, d, interval and seed.
It reports achieved CPU utilization rather than claiming exact 85% realized
utilization or independently retuning QPS for each curve.
One full-core worker per backend intentionally differs from the older LL
comparison's ten-worker quarter-core backend model.

For each client count and seed 901/902/903, run 35 YARP settings:
d=1/2/3/5/10 crossed with requested intervals 0/10/50/100/250/500/1000 ms.
Run LL-Po2C only once per client-count/seed, with no background polling.
Thus defaults give 108 trials, not 210; four client counts give 432.
Each trial has ten-second warmup and 90-second measurement. Fresh output
directories must not exist; `--resume` requires identical source, binaries,
configuration and scientific settings. Progress is checkpointed per cell.
An incomplete trial directory is preserved and rejected rather than overwritten.
Never run concurrently with another CPU experiment.

The label 0 means near-instant requested polling, implemented as 1 ms by default
(`--near-instant-ms`). It does not pass zero to the existing YARP setting:
historical `--yarp-poll-ms 0` still means matched Prequal probing budget.
Real sequential polling rounds can exceed the requested interval, especially
when many logical clients share a CPU. No perfect-information/oracle mode is
claimed. RPC overhead and generator CPU are part of the measured system;
they can make the latency curve nonmonotonic even before stale state matters.

YARP d candidates are distinct healthy servers sampled uniformly. Selection
minimizes cached server-wide RIF, with uniform random ties. The legacy d=2
sampling/tie RNG stream, two-second receipt-age TTL, and uniform healthy fallback
when any sampled report is unavailable/expired are preserved. d=1 is random
ranking but still pays the same all-server polling overhead as other YARP d
values. LL-Po2C uses only client-local outstanding counts: immediately updated
local accounting is not perfect or globally current server information.

Raw per-request CSV appends sampled cache RIFs, receipt ages and upper age bounds,
selected cached RIF/age bounds, and a fallback flag. For each probe, the true
server measurement happens between the local request-start and response-receipt
times. At selection, time since receipt is a lower bound on report age; time
since request-start is an upper bound. These bounds use the client's monotonic
clock and do not require clock synchronization across hosts. Unknown samples
use -1, not a measured zero. Existing columns and raw timeout/error statuses are
preserved. Raw server CSV keeps cumulative CPU, completed work and sampled RIF.

`stale_info.json` records exact settings, source, binary hashes, calibration and
per-cell manifests. `summary.csv` reports p50/p90/p99/p99.9 of the explicitly
deadline-capped, failure-penalized metric: successful latency is capped at five
seconds; any timeout, drop or error contributes five seconds. It separately
reports successful-request p99 (unavailable if none succeed), deadline-miss
rate (timeout status/request count), all-failure rate, successful throughput,
dispatch delay, client CPU and measured worker CPU.
Cache-age quantiles, unavailable/fallback fractions and selection checks are
reported rather than silently presenting fallback as ordinary cached routing.

Per-cell `rif-timeline.csv` aligns backend samples onto 250 ms fleet observation
times using each server's latest preceding sample, excluding snapshots with a
missing server or sample older than 500 ms. It reports per-server RIF, fleet
maximum/mean and population variance across replicas. Summary reports p99/max
of these sampled fleet maxima and mean/p99/max cross-replica variance.
These are approximate aligned snapshots, not exact simultaneous or instantaneous
peak queue measurements; the original server timelines remain available.

`plot_stale_info.py` recomputes summaries from raw request/server CSVs. The main
`stale-info-p99.png`/`.svg` uses log latency, requested polling interval on x,
five marked YARP d curves, individual seed dots and one horizontal LL mean.
LL shading is the range of its once-per-seed measurements, not a confidence
interval. Additional charts show successful-request p99, p50/p90/p99.9,
sampled fleet-max RIF p99, cross-replica RIF variance, deadline/all-failure rates,
and measured selected cache receipt-age p99. Missing successful quantiles remain
gaps; failure-limited quantiles are marked with crosses. Partial checkpoints
require explicit `--allow-partial` and retain visible coverage labels.

This tests whether the useful number of sampled choices changes with stale
server-state information. It does not prove a supermarket-model theorem:
the truncated-normal service distribution, finite fleet, RPCs and stale caches
do not satisfy all assumptions of standard idealized models. Exponential p99
degradation, a universally superior d=2, or YARP beating LL at short intervals
are hypotheses, not acceptance criteria. More choices can improve decisions,
or amplify attraction to an outdated low-RIF report. C3/Linear/Prequal could
support separate pool-size/freshness studies, but their biased retained pools
are not interchangeable with these uniformly sampled YARP candidates.

The completed `results/stale_info_sweep` batch contains all 108 trials measured
at source `00ccebc0b9d95c0f2d10a520cb8dcbac63fee8f8`, with exactly three
LL-Po2C baseline trials and zero selection violations or unavailable-cache
fallbacks. Calibration froze nominal capacity at 2990.549609066454 QPS and
offered load at 2541.967167706486 QPS. Across 24,731,712 measured requests,
28,861 timed out; no other request failures occurred. All timeouts belong to
YARP d=10 at 1000 ms, not to LL or the other YARP conditions.

Mean per-seed deadline-capped, failure-penalized p99 latency (ms):

| Requested poll ms | YARP d=1 | d=2 | d=3 | d=5 | d=10 |
|---|---:|---:|---:|---:|---:|
| 0 (1 ms near-instant) | 120.0 | 51.9 | 66.0 | 36.9 | 52.1 |
| 10 | 109.9 | 31.4 | 41.3 | 39.0 | 103.2 |
| 50 | 83.3 | 45.7 | 58.0 | 90.7 | 117.2 |
| 100 | 78.0 | 77.0 | 122.5 | 158.7 | 260.6 |
| 250 | 75.3 | 166.8 | 296.1 | 583.0 | 1171.0 |
| 500 | 76.2 | 305.8 | 592.0 | 1213.9 | 3135.5 |
| 1000 | 75.6 | 560.5 | 1136.6 | 2459.3 | 5000.0 |

LL-Po2C's once-per-seed p99 values are 32.9, 44.9 and 31.9 ms
(mean 36.6 ms), with zero timeouts. Its horizontal line is a reference drawn
from those three measurements, not independently measured delay invariance.
Among tested YARP choices, the lowest mean p99 shifts from d=5 at near-instant
polling, to d=2 at 10/50/100 ms, to d=1 at 250/500/1000 ms. At 100 ms,
d=2 and d=1 are nearly tied; three seeds do not establish significant rankings.
At 1000 ms, d=10 has a mean deadline-miss rate of 4.202% and successful-only
p99 of 4641.0 ms; the plotted 5000 ms p99 deliberately retains failures.

The queue measurements support sensitivity to stale state: mean per-seed p99
sampled fleet-max RIF at 1000 ms is 33.0/196.3/399.0/914.3/2231.3 for
d=1/2/3/5/10. Achieved per-trial worker CPU remains 84.15--86.24% of a core.
This is not solely an idle-capacity or low-offered-load effect.
Near-instant selected receipt-age p99 averages 9.4--12.0 ms, not zero;
at 1000 ms it is approximately 990 ms. These are lower age bounds.
Fast polling also costs CPU: mean aggregate client CPU is 0.90--0.92 cores
at near-instant versus 0.25--0.27 at 1000 ms. Even d=1, whose ranking ignores
cached RIF, improves as polling slows, demonstrating an overhead confound.
The results support fewer choices being more robust to stale reports in this
profile, not an exponential latency law or a universal optimal candidate count.

#### Joint choice/staleness surfaces and mean-response comparisons

`results/choice-surfaces` adds offline visualizations from the existing 108
stale-information trials and 240 client-local LL candidate trials. No workloads
are rerun and original measurements/charts are not overwritten:

```sh
MPLBACKEND=Agg python -m experiments.plot_choice_surfaces \
  --out results/choice-surfaces
```

`stale-choice-surfaces-c10.png`/`.svg` shows four aligned heatmaps: mean response
latency, p99 response latency, mean cross-replica RIF variance, and deadline-miss
rate. Columns are requested polling intervals, rows are distinct sampled routing
candidates d=1/2/3/5/10, and annotations are means across three seeds.
These are discrete measurements, not an interpolated surface. Colors are
log-like above one, with a linear region including zero; deadline rates use
linear colors. Each panel also gives the matched LL-Po2C baseline mean.
This is easier to compare than an occluded 3D surface and does not invent
measurements between settings.

Here d is the number of cached reports compared per routing decision, not the
number of network probes sent for that request: every YARP variant polls all
ten servers in background rounds. RIF variance is population variance across
replicas at each approximate aligned fleet snapshot, averaged over time, in
requests squared. It is not variance of request latency or temporal variance
of one server. RIF includes both queued and executing requests.

`stale-mean-response-c10.png`/`.svg` provides an empirical counterpart to an
average-time-versus-update-interval chart. The left panel uses the
deadline-capped, failure-penalized mean; the right uses the successful-only mean.
Both are end-to-end times from scheduled arrival to client completion, including
dispatch delay/RPC overhead, not solely backend residence time. Neither is the
uncensored expected completion time of jobs that timed out. LL-Po2C is a
horizontal once-per-seed reference, with its seed range shaded.
At 1000 ms, capped means are 18.15/166.59/324.50/682.82/1443.83 ms for
YARP d=1/2/3/5/10, versus the 11.22 ms matched LL baseline. The d=10
successful-only mean is 1287.60 ms. At 100 ms random already beats d=2 on
mean latency (18.50 versus 22.50 ms), despite nearly tied p99 values.

`ll-mean-response-load0.7/0.9.png` and
`ll-choice-surfaces-load0.7/0.9.png` (also SVG) show mean-versus-d curves by
logical-client count and candidate-count/client-count heatmaps for the earlier
LL profile. LL's information is client-private outstanding work, so it has no
polling-delay axis. That sweep uses quarter-core, ten-worker backends with
antagonist dynamics, versus the stale experiment's single full-core worker.
Do not overlay their absolute latencies as a matched LL/YARP comparison.
Within the older profile, moving from d=1 to d=2 lowers mean latency in every
tested client-count/load combination; further choices usually yield much
smaller changes.

`surface-summary.csv` preserves all 348 derived per-trial rows, including raw
request/failure counts and both means; `provenance.json` identifies the original
checkpoint hashes and measured source commits. Raw request CSVs are streamed
using the original arrival cohort and warmup boundaries. Every failure counts
as five seconds in the capped mean; successful-only means exclude failures
explicitly. RIF variance for LL is derived from its original server timelines.

The linked article is Michael Mitzenmacher's *How Useful Is Old Information?*
(IEEE TPDS, January 2000), not the separate power-of-two-choices survey:
<https://perso.ens-lyon.fr/loris.marchal/scheduling/Mitzenmacher.pdf>.
These measurements examine its qualitative stale-state/randomness questions
at ten servers, including deadline outcomes and one non-exponential service
distribution. They do not establish its claims over general system parameters,
prove finite-server bounds, or test heavy-tailed service/virtual-circuit routing.
Its Figure 8 independently draws report delays uniformly on [0, 2T]; Figure 9
uses exponential per-server update intervals. Our client-private sequential
periodic polling implements neither update model exactly.

Neither additional Figure 4 strategy is implemented here. **Time-based**
routing uses a common stale load histogram, arrival rate, and elapsed phase time
to expand the eligible posted-load threshold; it is not Prequal's HCL rule.
**Record-insert** immediately increments a shared global board on every arrival,
but reflects departures only at periodic refresh. Our `least_loaded_random`
resembles its minimum/tie-selection rule, but tracks only one client's work and
decrements on completion; it is not record-insert. YARP never increments its
cached server RIF on dispatch. Time-based, record-insert, and a matched
round-robin curve therefore cannot be added to this chart from existing cells.

### Supplemental experiment controls

`--slow-servers 5 --slow-multiplier 2` gives the last five backends twice the
requested CPU work per query, without changing their CPU allocation or adding
sleep-only latency. The default has no slow backends. Backend
`--work-multiplier` validates overflow before admission; telemetry continues
to measure actual worker CPU rather than nominal multiplied query cost.

The paper's Section 4 describes hot probes using strict `RIF > threshold`,
but Figure 9 calls maximum-tied replicas hot at Q=.999, suggesting `>=`.
The existing strict behavior remains the default. The user-approved
`--hcl-inclusive` option enables a separately labeled Figure 9 sensitivity
comparison; both variants retain Q=0 RIF-only and Q=1 latency-only endpoints.
Pool removal uses the same tie interpretation as selection.

With `--routing-diagnostics`, request records now include the actual client
RIF limit at selection, eligible pool occupancy, fallback and selected-hot
indicators. An infinite limit is represented by `infinite_limit=1` and
`rif_limit=-1`, not a fabricated finite threshold. These observations are
captured under the pool lock before reuse increments; they do not issue
additional probes or consume additional reuse budget. Existing measurements
remain unchanged.

Run the missing figures with:

```sh
MPLBACKEND=Agg python -u -m experiments.supplemental --out results/supplemental-corrected
```

The batch has 48 settings and three seeds (801-803), or 144 measurement trials:
seven probing rates for Figure 8; fourteen Q_RIF values for each of the strict
and inclusive Figure 9 variants; and thirteen Linear coefficients for
Appendix A / Figure 10. Each trial measures 90 seconds after ten-second warmup.
Ten servers and ten client processes keep the same physical-core placement.
These are independent trials, not a reconstruction of continuous transitions
or preserved backlog between steps; plot titles explicitly state this.

One homogeneous and one five-fast/five-slow low-load calibration measure
actual CPU cost and RIF-1 response times. Each setting then gets up to three
20-second CPU pilots (five-second warmup) on independent seed 1101. Offered
QPS is adjusted from actual work-thread counters to approach the requested
aggregate CPU: 150% of allocation for Figure 8, 75% for Figure 9 and 94% for
Appendix A. The resulting QPS initializes each measurement seed for that
setting, and alpha remains frozen. This is needed because changing routing
changes the fraction of queries receiving 2x work; fixed QPS alone would not
keep CPU constant.
All Figure 9 and Appendix A settings share the same heterogeneous calibration
and alpha; alpha is not refitted for individual Linear coefficients.

Every measurement reports actual CPU again. The absolute tolerance is five
percentage points of allocation; misses are retained and explicitly marked
`cpu_target_met=false`. In the corrected batch, a miss triggers up to four
same-seed retries, adjusting only QPS by target/observed CPU. Each attempt has
constant QPS, and every attempt's summary and histogram remains in the
checkpoint, raw files and `attempts.csv`. Final-cell plots use the first
CPU-valid attempt, or the fifth attempt with an explicit warning if none
meets the target. No latency ranking enters this control decision.
Missing the target in all three pilots emits an explicit warning and records
`pilot_target_met=false`; that independent seed cannot establish the CPU of
the measurement seed. The measurement and its bounded retries still run, and
only actual measured CPU determines `cpu_target_met`. All timeout/error observations receive the existing
five-second penalty in latency quantiles. The six-hour budget can produce a
partial batch, which is labeled `budget_exhausted` with full coverage retained.

`summary.csv` contains latency/RIF/observed-threshold quantiles, actual CPU,
pool occupancy, fallback frequency and dispatch/client CPU diagnostics.
`distributions.csv` and the checkpoint retain backend RIF, finite and infinite
client-limit counts, and five-percentage-point actual CPU bins. Backend RIF
and CPU are sampled at the existing 250 ms cadence; client limits are
request-weighted observations, not simultaneous fleet-wide limits.
The plots show available-seed mean quantiles rather than pooled percentile
estimates. Figure 9 includes both linear/log latency panels and a visible
CPU-distribution heatmap; the inclusive variant is a separate labeled chart.
No numerical or ranking agreement with the paper is assumed.

The original `results/supplemental` batch was stopped after finding two
measurement-model problems; `INVALIDATED.json` labels it diagnostic, not a
validated reproduction. Do not resume it or overwrite its observations.
The corrected driver explicitly enables `--retain-latency` and
`--work-conserving`; both default off in the general runner so earlier
workloads, including accepted Figure 6, remain reproducible.

Retained latency is the last reported nearest-RIF median when the recent window
is empty, or the last completed-query latency if no median has been reported.
The server marks it stale on the wire. Before the first completion, a marked
zero means unavailable: HCL uses RIF among cold candidates, and scored pool
policies use RIF, rather than treating zero as a measured fast response.
This explicitly chosen empty-window behavior is not specified by the paper.
Request diagnostics record selected latency, its stale flag, probe age, and
whether unavailable latency caused RIF fallback.
The short `--smoke` batch includes both Q=0 and Q=1 for each HCL variant;
the measurement summary explicitly reports zero-latency selection frequency.

Work-conserving pacing replaces fixed per-configured-worker shares with a
shared CPU-time reservation clock. Idle workers no longer strand capacity.
Measured CPU slices reserve aggregate wall time at the current available CPU
rate; reservations do not accumulate idle credit. Work preceding reservations
can burst by at most one small slice per active worker. The antagonist schedule
and severity are unchanged, so this is still an approximation to OS isolation,
not the original multicore testbed.

The corrected CPU heatmap normalizes each column to sample percentages, uses a
logarithmic frequency colorbar with a pale rare-sample color, reports repeat
counts, and overlays separately labeled fast/slow mean CPU. Pending columns
remain blank; black triangles identify settings with a measured CPU-target
miss. Out-of-tolerance observations remain included and flagged.

The driver saves progress after every pilot and trial. Resume with identical
experiment arguments plus `--resume`; the total `--budget-hours` may increase
(up to 24 hours), without restarting completed CPU-valid cells. Completed
CPU misses remain eligible for the remaining bounded attempts. The original
six-hour cap is not a completion criterion.

Source changes normally reject resumption. After explicitly reviewing a change
for scientific compatibility, `--reviewed-resume-source OLD_COMMIT` authorizes
that exact prior commit; the checkpoint records both commits in `source_history`,
and individual trial manifests retain their actual source. This is not permission
to combine measurements after workload, backend, or policy semantics change.
Incomplete trial
directories are preserved and must be moved aside before retrying; completed
measurements are never overwritten.

### Completed corrected supplemental measurements

`results/supplemental-corrected` contains all 144 accepted trials, each within
five percentage points of its CPU target, with no measured request failures
or selected zero-latency estimates. There were 230 measurement attempts;
the 86 CPU-target misses remain in the checkpoint and `attempts.csv`.
The original six-hour segment was resumed, preserving completed CPU-valid
cells. Accumulated driver runtime was approximately 7.14 hours.

Charts are `figure8`, `figure9` (strict HCL), `figure9-inclusive`, and
`figure10` (Appendix A), each in PNG/SVG format. Results below are three-seed
means of per-trial p99, not pooled percentiles or confidence intervals.

| Figure 8 probes/query | 4 | 2.828 | 2 | 1.414 | 1 | .707 | .5 |
|---|---:|---:|---:|---:|---:|---:|---:|
| p99 (ms) | 97.10 | 111.54 | 123.97 | 142.38 | 248.50 | 195.40 | 249.64 |

Lower probing generally hurts latency, especially near one probe per query,
but the curve is neither flat above one nor monotonic below it.

| Figure 9 HCL | Q=0 | Lowest tested mean | Q=.99 | Q=.999 | Q=1 |
|---|---:|---:|---:|---:|---:|
| Strict p99 (ms) | 118.41 | 100.35 at Q=.6561 | 254.74 | 354.89 | 485.09 |
| Inclusive p99 (ms) | 118.71 | 106.32 at Q=.9 | 187.58 | 253.97 | 488.43 |

Latency-only control is worse, and increasing latency preference shifts CPU
towards fast replicas. The paper's numerical optimum near Q=.99 is not
reproduced. Backend RIF p50 is zero, unlike the paper's example of five.
At inclusive Q=.59049, approximately 49% of selections are hot and 46% of
observed finite limits are zero; the paper's nearly-always-cold argument for
a 16-entry pool does not describe this six-entry, low-concurrency setting.

Appendix A's lowest tested mean p99 is 119.84 ms at lambda=.960, versus
201.13 ms for pure RIF at lambda=1. This does not reproduce the paper's
improvement towards pure RIF. Both cells are CPU-valid, but their observed
mean CPU differs (.9044 versus .9297 allocations); three seeds do not
establish a causal effect size or a precise optimum.

The CPU heatmap uses 250 ms worker-counter differences, expressed as a
percentage of the .25-core allocation: 100% allocation is 25% of one CPU
core, and 400% allocation is one full core. Offline redraws show both units:

```sh
MPLBACKEND=Agg python -m experiments.redraw_figure9_cpu \
  --out results/supplemental-corrected
```

This only reads accepted manifests and local server CSVs; it never starts
backends or changes measurements. `figure9-{strict,inclusive}-cpu-windows`
compares recorded 250 ms windows, aligned 1 s and 5 s counter differences,
and whole-trial per-server means. Coarser windows interpolate cumulative
counters at their boundaries and exclude windows without counter coverage.
`figure9-{strict,inclusive}-cpu-averaged` shows every server/trial mean,
cohort mean lines, and 10th-90th percentile bands, not confidence intervals.
Each cohort has 15 whole-trial observations per Q. These diagnostic averages
are not claimed to match the paper's unspecified CPU monitoring window.
Original charts remain unchanged. `figure9-cpu-redraw.json` preserves the
counts, means, percentiles and extrema for every window/cohort/Q.

For inclusive Q=0, fast/slow CPU averages are 17.93%/19.37% of one core.
At Q=.99 they are 26.66%/10.40%. Averaging narrows the initial fast/slow
10th-90th percentile widths from 22.54/27.97 percentage points at 250 ms
to 3.83/4.18 points over the whole trial. Near Q=1, substantial between-server
imbalance remains even in whole-trial means; it is not just chart noise.
The paper says CPU is allocation-normalized, but its Figure 9 raster has an
unlabeled numerical axis around 0-25. We cannot establish an exact conversion
between that display and ours from the supplied paper.

The retained-latency correction avoids falsely attractive zeros but does not
guarantee recovery from an old high estimate. For example, at Q=1/seed 802,
fast server 1's last warmup request was scheduled at 4.65 s and took about
1.17 s on the server; it received no requests during the 10-100 s measurement
interval. A probe reads completion history rather than executing fresh work.
Consequently, a retained bad estimate can keep a recovered server unattractive.
Actual probe values for rejected candidates were not logged, so this is a
supported feedback mechanism, not a reconstruction of every client's cache.

Low RIF is consistent with the measured arrival/residence-time regime, not
evidence of missing requests. At inclusive Q=0/seed 801, 358.34 requests/s
across ten servers and 14.89 ms mean server residence predict mean RIF .534
by Little's law; backend samples give .547, with 61% zero. A 75%-allocation
target is only .1875 core/server, with bursts up to one core when antagonists
are off. Scaling fleet and offered QPS together would not automatically
increase per-server concurrency. Changing from N=10/m=6 to N=100/m=16 also
changes the expected selected-probe reuse budget from 10 to about 1.316 at
the current probing/removal/drift settings, so it is not a pure sample-size
change. These limitations remain unresolved; no further experiment was run
to redraw or explain the CPU chart.

### Completed calibrated run

The calibrated run is saved in `results/figure7-reference-tuned`. All 54 trials
completed, covering three matched seeds for every policy/load combination.
The low-load calibration measured alpha=35.4375 ms from 652 RIF=1 observations
and nominal capacity=682.40 QPS. The measured intervals contain 886,869 requests,
40 deadline expirations, and no dispatch drops. Prequal, C3 and Linear had no
measured failures. Mean per-repeat percentiles are:

| Policy | p90 / p99 at 70% (ms) | p90 / p99 at 90% (ms) |
|---|---:|---:|
| Random | 665.0 / 1923.5 | 980.6 / 3015.3 |
| RR | 655.7 / 1995.3 | 974.8 / 3237.4 |
| WRR | 611.3 / 1786.2 | 944.7 / 3039.6 |
| LL | 117.8 / 507.6 | 102.6 / 492.0 |
| LL-Po2C | 147.8 / 528.6 | 156.7 / 578.7 |
| YARP-Po2C | 165.2 / 755.5 | 156.5 / 848.2 |
| Linear | 88.8 / 506.0 | 82.9 / 506.7 |
| C3 | 78.4 / 403.0 | 79.5 / 404.9 |
| Prequal | 78.8 / 403.1 | 78.4 / 402.5 |

This profile widens the separation from Random/RR/WRR and makes Prequal better
than the calibrated Linear variant. It does **not** reproduce every Figure 7
finding: Prequal and C3 effectively tie, LL still beats LL-Po2C, and YARP-Po2C
remains slower than LL-Po2C. C3 and Prequal's per-repeat p99 sample standard
deviations are roughly 60-65 ms, much larger than their 0.1-2.4 ms mean gaps.
Do not interpret these results as a demonstrated 3-8% Prequal advantage or
90% qualitative agreement. Figure 6 and the original Figure 7 artifacts remain
unchanged.

Plots can be regenerated without rerunning processes:

```sh
MPLBACKEND=Agg python metrics/analysis.py results/figure6/manifest.json
MPLBACKEND=Agg python metrics/analysis.py results/figure7/manifest.json
```

## Small-fleet runs on the IITH AI server

Run on 2026-11-05 with `experiments.run_experiment` on a shared server, one run at a time, at nice 10. Prequal-only sensitivity runs take about 107 s each. All runs exited 0.

| Run | Config | Duration | Output |
|---|---|---|---|
| Fig 6, N=10 | `load_ramp.yaml`, `--servers 10` | 1881 s | `figures/fig6-load-ramp-n10-small-fleet.{png,svg}` |
| Fig 7, N=9 | `selection_rules_calibrated.yaml`, `--servers 9` | 2291 s | `figures/fig7-selection-rules-n9-small-fleet.{png,svg}` |
| Fig 6, N=9 | `load_ramp.yaml`, `--servers 9` | 1887 s | `figures/fig6-load-ramp-n9-small-fleet.{png,svg}` |
| Fig 7, N=10 | `selection_rules_calibrated.yaml`, `--servers 10` | 2362 s | `figures/fig7-selection-rules-n10-small-fleet.{png,svg}` |
| Pool size 2, 3, 5 | Prequal only | about 107 s each | local `results/server-small-fleet/` |
| Probe rate 1, 5 | Prequal only | about 107 s each | local `results/server-small-fleet/` |
| Q_RIF 0.2, 0.84 | Prequal only | about 107 s each | local `results/server-small-fleet/` |
| Max probe age 250 ms and 4000 ms, N=6 and N=12 | Prequal only | 106-115 s each | local `results/server-small-fleet/` |

Raw output (about 730 MB) stays in the git-ignored `results/server-small-fleet/`, with run logs in its `logs/` folder.
