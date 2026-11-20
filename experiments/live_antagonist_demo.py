"""Capture real Prequal/WRR traffic, decode with Lua, and overlay sampled capacity."""

import argparse
import copy
import csv
import hashlib
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import sys

import numpy as np

from experiments import analyze_network as network
from experiments import run_experiment as runner


def require_idle():
    """Do not overlap this diagnostic workload with another repository experiment."""
    for process in Path("/proc").iterdir():
        if not process.name.isdigit() or int(process.name) == os.getpid():
            continue
        try:
            if (process / "cwd").resolve() != runner.ROOT:
                continue
            command = (process / "cmdline").read_bytes().decode().split("\0")
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        executable = Path(command[0]).name
        if executable in ("backend_server", "workload_generator") or (
            executable.startswith("python") and any(
                item.startswith(("experiments.validate_", "experiments.run_experiment",
                                 "experiments.reproduce_scaled", "experiments.live_antagonist_demo"))
                or item.endswith("/run_experiment.py") for item in command
            )
        ):
            raise RuntimeError(f"experiment process {process.name} is active; "
                               "wait for it to finish before running this demo")


def demo_settings(options, output):
    return runner.options([
        "--config", str(runner.ROOT / "experiments/configs/selection_rules.yaml"),
        "--out", str(output), "--servers", str(options.servers),
        "--clients", str(options.servers), "--auto-fit",
        "--server-cores", str(options.server_cores), "--workers", "1",
        "--policies", "prequal", "wrr", "--loads", ".7", "--no-plot",
        "--routing-diagnostics", "--q-rif", ".75", "--repeats", "1",
        "--seed", str(options.seed), "--repeat-seeds", str(options.seed),
        "--antagonist-pattern", "periodic", "--antagonist-multiplier", "8",
        "--phase-seconds", str(options.capture_reference_seconds + 6),
        "--warmup-seconds", "5", "--calibration-seconds", "6",
        "--network-monitor-seconds", "1",
        "--network-monitor-window", "post-warmup",
        "--network-monitor-packets", str(options.max_packets),
        "--port", str(options.port),
        "--label", "Live networking diagnostic; periodic synthetic capacity loss",
    ])


def capacity_overlay(manifest, trial, decoded, bin_seconds):
    capture = decoded["capture"]
    required = ("clock_anchor_epoch", "clock_anchor_monotonic_us",
                "end_clock_anchor_epoch", "end_clock_anchor_monotonic_us")
    if any(key not in capture for key in required):
        raise ValueError("capture has no paired clock anchors; recapture with the live demo")
    drift = ((capture["end_clock_anchor_epoch"] - capture["clock_anchor_epoch"]) -
             (capture["end_clock_anchor_monotonic_us"] -
              capture["clock_anchor_monotonic_us"]) / 1e6)
    if abs(drift) > .05:
        raise ValueError(f"wall/monotonic clock mapping changed by {drift:.3f}s during capture")
    duration = decoded["capture_duration_s"]
    if duration + .5 < capture["seconds"]:
        raise ValueError("capture ended early (possibly packet limit); increase --max-packets")
    servers = capture["servers"]
    edges = np.append(np.arange(0, duration, bin_seconds), duration)
    widths = np.diff(edges)
    counts = np.zeros((servers, len(widths)))
    fractions = np.zeros_like(counts)
    states, intervals, hashes = [], [], {}
    on_seconds = np.zeros(servers)
    on_counts = np.zeros(servers)
    max_gap = 0.
    for backend, start in enumerate(trial["server_starts_us"]):
        path = Path(trial["path"]) / f"server-{backend}.csv"
        hashes[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
        with path.open() as stream:
            rows = list(csv.DictReader(stream))
        times = np.array([
            (start + int(row["elapsed_us"]) - capture["clock_anchor_monotonic_us"]) / 1e6
            + capture["clock_anchor_epoch"] - capture["start_epoch"] for row in rows
        ])
        available = np.array([float(row["available"]) for row in rows])
        if (len(times) < 2 or not np.all(np.isfinite(times)) or
                not np.all(np.isfinite(available)) or np.any(np.diff(times) <= 0) or
                times[0] > 0 or times[-1] < duration):
            raise ValueError(f"capacity samples do not cover the capture: {path}")
        on = available <= manifest["antagonist_on_capacity"] * 1.001
        states.append((times, on))
        active = []
        for i in range(len(times) - 1):
            lower, upper = max(0., times[i]), min(duration, times[i+1])
            if upper <= lower:
                continue
            max_gap = max(max_gap, times[i+1] - times[i])
            if on[i]:
                if active and math.isclose(active[-1][0] + active[-1][1], lower, abs_tol=1e-6):
                    active[-1] = (active[-1][0], upper - active[-1][0])
                else:
                    active.append((lower, upper - lower))
                on_seconds[backend] += upper - lower
                fractions[backend] += np.maximum(
                    0, np.minimum(edges[1:], upper) - np.maximum(edges[:-1], lower)) / widths
        intervals.append(active)
    if len(states) != servers:
        raise ValueError("backend start timestamps do not match the captured fleet")
    query_count = constrained_queries = 0
    with Path(decoded["query_events_csv"]).open() as stream:
        for row in csv.DictReader(stream):
            t = float(row["epoch"]) - capture["start_epoch"]
            backend = int(row["backend"])
            if not 0 <= t < duration or not 0 <= backend < servers:
                raise ValueError("decoded query outside capture window or fleet")
            index = np.searchsorted(edges, t, side="right") - 1
            counts[backend, index] += 1
            times, on = states[backend]
            is_on = bool(on[np.searchsorted(times, t, side="right") - 1])
            on_counts[backend] += is_on
            constrained_queries += is_on
            query_count += 1
    if query_count == 0:
        raise ValueError("capture contains no application queries")
    off_seconds = duration - on_seconds
    per_server = []
    for backend in range(servers):
        per_server.append({
            "backend": backend, "on_seconds": float(on_seconds[backend]),
            "off_seconds": float(off_seconds[backend]),
            "on_queries": int(on_counts[backend]),
            "off_queries": int(counts[backend].sum() - on_counts[backend]),
            "on_qps": float(on_counts[backend] / on_seconds[backend])
            if on_seconds[backend] else None,
            "off_qps": float((counts[backend].sum() - on_counts[backend]) / off_seconds[backend])
            if off_seconds[backend] else None,
        })
    expected = float(np.sum(counts.sum(axis=0) * fractions.mean(axis=0)))
    report = {
        "policy": capture["policy"], "queries": query_count,
        "queries_to_constrained_servers": constrained_queries,
        "uniform_routing_expected_constrained_queries": expected,
        "constrained_routing_ratio_to_uniform": constrained_queries / expected if expected else None,
        "ratio_note": "Below 1 means fewer queries to ON servers than time-bin uniform routing; "
                      "descriptive, not causal or proof of zero routing.",
        "clock_mapping_drift_s": drift,
        "clock_anchor_bracket_us": capture.get("clock_anchor_bracket_us"),
        "max_capacity_sample_gap_s": max_gap,
        "alignment_note": "Capacity is previous-sample-held, not exact transition timing. "
                          "Backend starts use RPC midpoint estimates; boundary queries are uncertain.",
        "capacity_csv_sha256": hashes, "packet_provenance": decoded,
        "per_server": per_server,
    }
    return {"report": report, "edges": edges, "qps": counts / widths,
            "intervals": intervals, "duration": duration}


def plot_overlays(data, output, bin_seconds):
    import matplotlib.pyplot as plt
    from matplotlib.patches import Patch

    policies = list(data)
    first = data[policies[0]]["report"]["per_server"]
    selected = sorted(sorted(range(len(first)), key=lambda server: (
        -min(first[server]["on_seconds"], first[server]["off_seconds"]), server))[:3])
    vmax = max(float(item["qps"].max()) for item in data.values())
    fig, axes = plt.subplots(1 + len(selected), len(policies), squeeze=False,
                             figsize=(14, 4 + 2.2 * len(selected)), constrained_layout=True)
    for column, policy in enumerate(policies):
        item = data[policy]
        ax = axes[0, column]
        image = ax.pcolormesh(item["edges"], np.arange(item["qps"].shape[0]+1)-.5,
                              item["qps"], cmap="Blues", vmin=0, vmax=vmax, rasterized=True)
        for backend, active in enumerate(item["intervals"]):
            ax.broken_barh(active, (backend-.5, 1), facecolors="none",
                           edgecolors="red", linewidth=.3, hatch="///")
        ratio = item["report"]["constrained_routing_ratio_to_uniform"]
        ax.set(title=f"{policy}: constrained-routing ratio {ratio:.2f}" if ratio is not None
               else f"{policy}: no ON exposure", ylabel="Backend ID")
        fig.colorbar(image, ax=ax, label="Lua-decoded application QUERY / second")
        for row, backend in enumerate(selected, 1):
            ax = axes[row, column]
            ax.stairs(item["qps"][backend], item["edges"], color="tab:blue")
            for lower, width in item["intervals"][backend]:
                ax.axvspan(lower, lower+width, color="red", alpha=.18)
            ax.set(ylabel=f"Server {backend}\nQUERY/s", ylim=(0, vmax * 1.05))
        for ax in axes[:, column]:
            ax.set_xlim(0, item["duration"])
            ax.set_xlabel("Wall seconds from capture start")
            ax.ticklabel_format(axis="both", style="plain", useOffset=False)
    fig.legend(handles=[Patch(facecolor="red", alpha=.18,
                              label="Antagonist ON: sampled synthetic capacity reduction")],
               loc="lower center", ncol=1, bbox_to_anchor=(0.5, -0.02))
    fig.suptitle(f"Live capture -> TShark + Lua -> routing/capacity overlay ({bin_seconds:g}s bins)\n"
                 "Blue: packet evidence. Red: internal capacity metrics. "
                 "Sequential runs; same seed, not synchronized transitions.\n"
                 "Trace servers selected by ON/OFF exposure only, not routing differences.")
    fig.savefig(output / "antagonist-overlay.png", dpi=160)
    plt.close(fig)
    (output / "antagonist-overlay.json").write_text(json.dumps({
        policy: item["report"] for policy, item in data.items()}, indent=2) + "\n")


def run(options):
    if (not math.isfinite(options.capture_reference_seconds) or
            options.capture_reference_seconds < 20 or not math.isfinite(options.bin_seconds) or
            options.bin_seconds <= 0):
        raise ValueError("capture must span >=20 reference seconds; bin-seconds must be positive")
    args = demo_settings(options, options.out / "settings")
    if options.dry_run:
        print(json.dumps(vars(args), default=str, indent=2))
        return
    require_idle()
    subprocess.run([sys.executable, runner.ROOT / "experiments/network_monitor.py", "--check"],
                   check=True)
    runner.check_cpu_quota(args)
    output = options.out.resolve()
    output.mkdir(parents=True, exist_ok=False)
    state = {"status": "calibrating", "policies": ["prequal", "wrr"],
             "design": "70% offered load; periodic 2s ON/8s OFF reference-time episodes; "
                       "8x capacity reduction; same seed and fresh shared calibration; "
                       "unchanged report budgets. Not the paper's natural antagonists."}
    try:
        runner.write_manifest(output / "demo.json", state)
        bootstrap_qps = args.servers * args.allocation * 1e6 / runner.expected_work_cost(args)
        bootstrap, _ = runner.scaled_timings(args, bootstrap_qps)
        bootstrap.network_monitor_seconds = 0
        print("Calibrating; no packet decoding runs during measured workloads.", flush=True)
        calibration = runner.calibrate(bootstrap, output, runner.experiment_placement(args))
        _, timing = runner.scaled_timings(args, calibration["nominal_qps"])
        args.network_monitor_seconds = options.capture_reference_seconds * timing["factor"]
        data = {}
        for policy in state["policies"]:
            require_idle()
            cell = copy.deepcopy(args)
            cell.out, cell.policies = output / policy, [policy]
            state.update(status="capturing", active=policy, timing=timing)
            runner.write_manifest(output / "demo.json", state)
            print(f"{policy}: capturing {args.network_monitor_seconds:.1f} wall seconds. "
                  f"PCAP will be under {cell.out}; plotting after clients stop.", flush=True)
            manifest = runner.run(cell, calibration=calibration)
            trial = manifest["trials"][0]
            captures = list(Path(trial["path"]).glob("*.capture.json"))
            if len(captures) != 1:
                raise ValueError(f"expected exactly one capture, found {len(captures)}")
            metadata = json.loads(captures[0].read_text())
            drops = re.search(r"(\d+) packets dropped by kernel", metadata["capture_log"])
            if not drops or int(drops[1]):
                raise RuntimeError("packet capture drops are nonzero or unknown; inspect capture log")
            prefix = output / f"packets-{policy}"
            decoded = network.decode_capture(metadata, prefix, query_events=True)
            if decoded["bad_frames"]:
                raise RuntimeError("Lua reported malformed RPC frames; inspect packet evidence")
            data[policy] = capacity_overlay(manifest, trial, decoded, options.bin_seconds)
            plot_overlays(data, output, options.bin_seconds)
            print(f"Updated {output / 'antagonist-overlay.png'}", flush=True)
        state.update(status="complete", active=None)
    except BaseException as error:
        state.update(status="failed", error=str(error))
        raise
    finally:
        runner.write_manifest(output / "demo.json", state)


def options(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--servers", type=int, default=100)
    parser.add_argument("--server-cores", type=int, default=8)
    parser.add_argument("--seed", type=int, default=3301)
    parser.add_argument("--capture-reference-seconds", type=float, default=30)
    parser.add_argument("--bin-seconds", type=float, default=2)
    parser.add_argument("--max-packets", type=int, default=5000000)
    parser.add_argument("--port", type=int, default=19000)
    parser.add_argument("--dry-run", action="store_true")
    return parser.parse_args(argv)


if __name__ == "__main__":
    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        run(options())
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as error:
        print(f"live antagonist demo failed: {error}", file=sys.stderr)
        sys.exit(1)
