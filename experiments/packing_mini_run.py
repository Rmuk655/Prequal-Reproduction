"""Short calibrated dedicated/packed policy control plus a Figure 6 heatmap check."""

import argparse
import copy
import csv
import json
from pathlib import Path
import signal
import time

from experiments import run_experiment as runner
from experiments.retain_results import compact
from experiments.workload_preflight import assess


POLICIES = ["random", "round_robin", "wrr", "yarp_po2c", "linear", "c3", "prequal"]


def completed_measurement(path, args):
    manifest = json.loads(path.read_text())
    settings = manifest["reference_settings"]
    keys = ("figure", "servers", "clients", "workers", "servers_per_core", "policies",
            "loads", "seed", "phase_seconds", "warmup_seconds", "cost_mean",
            "cost_sd", "allocation", "burst", "antagonist_pattern",
            "antagonist_on_ms", "antagonist_off_ms", "antagonist_multiplier",
            "q_rif", "linear_lambda", "history_ms", "pool_size")
    if manifest["status"] != "complete" or any(
        settings[key] != getattr(args, key) for key in keys
    ):
        raise ValueError(f"existing run is incomplete or has different settings: {path}")
    print(f"Reusing completed measurement: {path}", flush=True)
    return manifest


def plot_comparison(rows, output):
    import matplotlib.pyplot as plt

    loads = sorted({row["load"] for row in rows})
    policies = list(dict.fromkeys(row["policy"] for row in rows))
    fig, axes = plt.subplots(2, len(loads), figsize=(10 * len(loads), 7),
                             squeeze=False, constrained_layout=True)
    for column, load in enumerate(loads):
        for layout, offset, color in (("dedicated", -.18, "#4477aa"), ("packed", .18, "#ee8844")):
            selected = {row["policy"]: row for row in rows
                        if row["layout"] == layout and row["load"] == load}
            for ax, metric, label in (
                (axes[0, column], "p99_reference_ms", "p99 latency (reference ms)"),
                (axes[1, column], "mean_client_outstanding", "Mean outstanding requests / client"),
            ):
                ax.bar([i + offset for i in range(len(policies))],
                       [selected[p][metric] for p in policies], width=.36, label=layout, color=color)
                ax.set_ylabel(label)
                ax.set_xticks(range(len(policies)), policies, rotation=15)
                ax.grid(axis="y", alpha=.2)
        axes[0, column].set_title(f"{load:.0%} load")
    axes[0, 0].legend()
    fig.suptitle("Matched small fleet, one seed; diagnostic, not a paper reproduction")
    fig.savefig(output / "packing-comparison.png", dpi=150)
    plt.close(fig)


def run(options):
    output = options.out.resolve()
    output.mkdir(parents=True, exist_ok=options.resume)
    path = output / "mini-run.json"
    if options.resume:
        saved = json.loads(path.read_text())
        if saved["status"] != "failed":
            raise ValueError("resume requires a failed mini-run, not active or complete measurements")
    state = {"status": "running", "started_epoch": time.time(), "rows": [], "layouts": {},
             "limitations": [
                 "One seed and short phases are diagnostics, not statistical or paper equivalence.",
                 "Same small fleet across packing; not a full 100-server test.",
                 "No ranking-based pass criterion or policy tuning.",
             ]}
    runner.write_manifest(path, state)
    try:
        for layout, packing in (("dedicated", 1), ("packed", options.packing)):
            command = [
                "--config", str(options.config),
                "--servers", str(options.servers), "--clients", str(options.servers),
                "--workers", "10", "--client-processes", "2", "--client-cores", "1",
                "--servers-per-core", str(packing), "--slow-servers", "0",
                "--loads", *map(str, options.loads), "--policies", *options.policies,
                "--phase-seconds", "6", "--warmup-seconds", "2", "--calibration-seconds", "6",
                "--time-scale", "auto", "--seed", "201", "--repeats", "1",
                "--repeat-seeds", "201", "--routing-diagnostics", "--no-plot",
                "--out", str(output / layout / "policies"),
            ]
            args = runner.options(command)
            args.out = Path(args.out)
            args.no_plot = not (
                set(args.loads) == {.7, .9}
                and set(args.policies) - runner.LL_POLICIES == set(runner.POLICIES) - runner.LL_POLICIES
                and len(set(args.policies) & runner.LL_POLICIES) == 1
            )
            args.label = (f"{args.label or 'Matched small fleet'}; {layout}, "
                          f"{options.servers} servers, one seed, short diagnostic")
            print(f"Mini-run {layout}: {args.servers} servers, ten workers, "
                  f"{packing} servers/core; fresh calibration", flush=True)
            existing = args.out / "manifest.json"
            if options.resume and existing.exists():
                manifest = completed_measurement(existing, args)
            else:
                manifest = runner.run(args)
            reports = [assess(args.out / "manifest.json", i) for i in range(len(manifest["trials"]))]
            rows = [{"layout": layout, **phase} for report in reports for phase in report["phases"]]
            state["rows"].extend(rows)
            state["layouts"][layout] = {"packing": packing, "timing": manifest["timing"],
                                       "workload_reports": reports}
            runner.write_manifest(path, state)
            ramp = copy.deepcopy(args)
            ramp.figure = "6"
            ramp.loads = [.5, 1.1]
            ramp.no_plot = False
            ramp.out = output / layout / "figure6"
            existing_ramp = ramp.out / "manifest.json"
            ramp_manifest = (completed_measurement(existing_ramp, ramp)
                             if options.resume and existing_ramp.exists() else
                             runner.run(ramp, calibration=manifest["calibration"]))
            state["layouts"][layout]["ramp_reports"] = [
                assess(ramp.out / "manifest.json", i) for i in range(len(ramp_manifest["trials"]))
            ]
            state["layouts"][layout]["cpu_plot_window_wall_s"] = ramp_manifest["timing"]["factor"]
            runner.write_manifest(path, state)
        with (output / "packing-comparison.csv").open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(state["rows"][0]))
            writer.writeheader()
            writer.writerows(state["rows"])
        plot_comparison(state["rows"], output)
        if not options.keep_raw:
            for layout in ("dedicated", "packed"):
                compact(output / layout / "policies/manifest.json", apply=True)
                compact(output / layout / "figure6/manifest.json", apply=True)
        state["status"] = "complete"
        state["completed_epoch"] = time.time()
    except BaseException as error:
        state["status"] = "failed"
        state["error"] = f"{type(error).__name__}: {error}"
        raise
    finally:
        runner.write_manifest(path, state)
    print(f"Saved {output}; no paper-fidelity claim", flush=True)
    return state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--servers", type=int, default=9)
    parser.add_argument("--packing", type=int, default=3)
    parser.add_argument("--config", type=Path,
                        default=runner.ROOT / "experiments/configs/selection_rules.yaml")
    parser.add_argument("--loads", type=float, nargs="+", default=[.7])
    parser.add_argument("--policies", nargs="+", default=POLICIES,
                        choices=list(dict.fromkeys(runner.POLICIES + sorted(runner.LL_POLICIES))))
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--keep-raw", action="store_true")
    parser.add_argument("--resume", action="store_true",
                        help="reuse completed policy measurements from a failed mini-run")
    args = parser.parse_args()
    if not 3 <= args.servers <= len(runner.physical_cores()) - 2:
        parser.error("servers must fit dedicated cores with one client and one spare core")
    if args.packing < 2:
        parser.error("packing must be at least two")
    run(args)


if __name__ == "__main__":
    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    main()
