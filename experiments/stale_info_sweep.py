"""Measure local versus cached server-RIF choices without assuming a winner."""

import argparse
import hashlib
import json
import math
from pathlib import Path
import random
import subprocess

from experiments import run_experiment as runner
from experiments.compare_ll_clients import write_table
from experiments import plot_stale_info as plots


def source_identity():
    if subprocess.run(["git", "diff", "--quiet", "HEAD"], cwd=runner.ROOT).returncode:
        raise ValueError("commit tracked source changes before measuring or resuming")
    return subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=runner.ROOT, text=True
    ).strip()


def binary_identity():
    return {
        str(path.relative_to(runner.ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in (runner.ROOT / "build/backend/backend_server",
                     runner.ROOT / "build/workload-generator/workload_generator")
    }


def option_settings(options):
    return {k: str(v) if isinstance(v, Path) else v for k, v in vars(options).items()}


def jobs(clients, seeds, candidates, intervals):
    result = []
    for client_count in clients:
        for seed in seeds:
            result.append({"clients": client_count, "seed": seed, "policy": "ll_po2c",
                           "candidates": 2, "poll_interval_ms": None})
            for count in candidates:
                for interval in intervals:
                    result.append({"clients": client_count, "seed": seed,
                                   "policy": f"yarp_po{count}c", "candidates": count,
                                   "poll_interval_ms": interval})
    random.Random(919).shuffle(result)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--config", type=Path,
                        default=runner.ROOT / "experiments/configs/stale_info_sweep.yaml")
    parser.add_argument("--clients", type=int, nargs="+")
    parser.add_argument("--seeds", type=int, nargs="+", default=[901, 902, 903])
    parser.add_argument("--candidate-counts", type=int, nargs="+", default=[1, 2, 3, 5, 10],
                        choices=[1, 2, 3, 5, 10])
    parser.add_argument("--poll-intervals-ms", type=float, nargs="+",
                        default=[0, 10, 50, 100, 250, 500, 1000])
    parser.add_argument("--near-instant-ms", type=float, default=1)
    parser.add_argument("--measurement-seconds", type=float, default=90)
    parser.add_argument("--warmup-seconds", type=float, default=10)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args(argv)
    base = runner.options(["--config", str(args.config), "--out", str(args.out)])
    clients = args.clients if args.clients is not None else [base.clients]
    if (any(n < 10 or n > 1000 for n in clients) or len(set(clients)) != len(clients)
            or any(seed < 0 for seed in args.seeds) or len(set(args.seeds)) != len(args.seeds)
            or len(set(args.candidate_counts)) != len(args.candidate_counts)
            or len(set(args.poll_intervals_ms)) != len(args.poll_intervals_ms)
            or any(not math.isfinite(p) or p < 0 or p > 1000 for p in args.poll_intervals_ms)
            or not math.isfinite(args.near_instant_ms) or not 0 < args.near_instant_ms < 10
            or any(0 < p <= args.near_instant_ms for p in args.poll_intervals_ms)
            or not math.isfinite(args.measurement_seconds) or args.measurement_seconds <= 0
            or not math.isfinite(args.warmup_seconds) or args.warmup_seconds < 0):
        parser.error("invalid clients, seeds, candidates, polling intervals or phase durations")
    if (base.figure != "7" or base.servers != 10 or base.client_processes != 10 or base.repeats != 1
            or base.loads != [.85] or not base.no_plot or not base.routing_diagnostics
            or base.allocation != 1 or base.burst != 1 or base.antagonist_multiplier != 1
            or not base.work_conserving or base.retain_latency or base.workers != 1):
        raise ValueError("stale sweep requires its full-core, one-worker, fixed .85-load profile")
    base.phase_seconds = args.measurement_seconds + args.warmup_seconds
    base.warmup_seconds = args.warmup_seconds
    settings = {
        "config": str(args.config.resolve()), "clients": clients, "seeds": args.seeds,
        "candidate_counts": args.candidate_counts, "poll_intervals_ms": args.poll_intervals_ms,
        "near_instant_ms": args.near_instant_ms,
        "runner": {k: v for k, v in option_settings(base).items() if k != "out"},
    }
    commit, binaries = source_identity(), binary_identity()
    output = args.out.resolve()
    checkpoint = output / "stale_info.json"
    if args.resume:
        state = json.loads(checkpoint.read_text())
        if (state["settings"] != settings or state["source_commit"] != commit
                or state["binaries"] != binaries):
            raise ValueError("resume requires identical source, binaries and scientific settings")
    else:
        output.mkdir(parents=True, exist_ok=False)
        state = {"source_commit": commit, "binaries": binaries, "settings": settings,
                 "cells": [], "status": "calibrating"}
    runner.write_manifest(checkpoint, state)
    try:
        state.pop("error", None)
        if "calibration" not in state:
            base.clients = 10
            state["calibration"] = runner.calibrate(base, output, runner.placement(10))
            runner.write_manifest(checkpoint, state)
        state["status"] = "running"
        runner.write_manifest(checkpoint, state)
        for key in jobs(clients, args.seeds, args.candidate_counts, args.poll_intervals_ms):
            if any(cell["key"] == key for cell in state["cells"]):
                continue
            interval = key["poll_interval_ms"]
            suffix = "baseline" if interval is None else f"p{interval:g}"
            directory = output / "cells" / (
                f"c{key['clients']}-{key['policy']}-{suffix}-s{key['seed']}")
            directory.parent.mkdir(exist_ok=True)
            options = argparse.Namespace(**vars(base))
            options.clients, options.repeat_seeds = key["clients"], [key["seed"]]
            options.policies, options.out = [key["policy"]], str(directory)
            options.yarp_poll_ms = (
                args.near_instant_ms if interval == 0 else interval if interval is not None else 0
            )
            path = directory / "manifest.json"
            print(f"Stale information sweep: {key}; effective poll={options.yarp_poll_ms} ms",
                  flush=True)
            if path.exists():
                manifest = json.loads(path.read_text())
                if (manifest["status"] != "complete" or manifest["source_commit"] != commit
                        or manifest["settings"] != option_settings(options)
                        or manifest["calibration"] != state["calibration"]):
                    raise ValueError(f"incomplete or incompatible trial retained at {directory}")
            else:
                manifest = runner.run(options, state["calibration"])
            summary, timeline = plots.summarize(manifest)
            write_table(directory / "rif-timeline.csv", timeline)
            state["cells"].append({"key": key, "manifest": str(path),
                                   "effective_poll_ms": options.yarp_poll_ms if interval is not None else None,
                                   "summary": summary})
            runner.write_manifest(checkpoint, state)
            write_table(output / "summary.csv", [
                {**cell["key"], "effective_poll_ms": cell["effective_poll_ms"], **cell["summary"]}
                for cell in state["cells"]])
        state["status"] = "complete"
        runner.write_manifest(checkpoint, state)
        plots.plot(output, state)
    except BaseException as error:
        state["status"], state["error"] = "failed", str(error)
        raise
    finally:
        runner.write_manifest(checkpoint, state)
    print(f"Saved {checkpoint}; {len(state['cells'])} trials; status={state['status']}", flush=True)


if __name__ == "__main__":
    main()
