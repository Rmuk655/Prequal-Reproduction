"""Sequential scaled Figure 6/7 measurements, then offline network diagnostics."""

import argparse
import json
from pathlib import Path
import signal
import time

from experiments import run_experiment as runner


def figure_options(args, figure, output):
    profile = "load_ramp" if figure == "6" else "selection_rules"
    command = [
        "--config", str(runner.ROOT / f"experiments/configs/{profile}.yaml"),
        "--servers", str(args.servers),
        "--clients", str(args.servers if args.clients is None else args.clients),
        "--workers", str(args.workers),
        "--auto-fit", "--slow-servers", "0", "--routing-diagnostics",
        "--time-scale", args.time_scale, "--wrr-report-ms", "0", "--yarp-poll-ms", "0",
        "--phase-seconds", str(args.phase_seconds),
        "--calibration-seconds", str(args.calibration_seconds),
        "--network-monitor-seconds", str(args.capture_seconds),
        "--network-monitor-packets", str(args.capture_packets),
        "--repeats", str(len(args.seeds)), "--repeat-seeds", *map(str, args.seeds),
        "--seed", str(args.seeds[0]), "--out", str(output),
    ]
    if args.server_cores is not None:
        command.extend(["--server-cores", str(args.server_cores)])
    if args.warmup_seconds is not None:
        command.extend(["--warmup-seconds", str(args.warmup_seconds)])
    if args.client_exit_grace_seconds is not None:
        command.extend(["--client-exit-grace-seconds", str(args.client_exit_grace_seconds)])
    if args.skip_workload_preflight:
        command.append("--skip-workload-preflight")
    if args.check_workload_preflight:
        command.append("--check-workload-preflight")
    if figure == "6":
        command.extend(["--loads", *map(str, runner.SHARED_RAMP_LOADS)])
    return runner.options(command)


def run(args):
    output = args.out.resolve()
    options = {figure: figure_options(args, figure, output / f"figure{figure}") for figure in ("6", "7")}
    output.mkdir(parents=True, exist_ok=False)
    path = output / "batch.json"
    batch = {"status": "running", "started_epoch": time.time(), "completed_figures": [],
             "seeds": args.seeds, "slow_servers": 0, "offline_network_analysis": "pending",
             "description": "Shared-core, throughput-time-scaled adaptation; identical-work backends"}
    runner.write_manifest(path, batch)
    try:
        for figure, settings in options.items():
            batch["active_figure"] = figure
            runner.write_manifest(path, batch)
            print(f"Starting Figure {figure}: {settings.out}", flush=True)
            runner.run(settings)
            batch["completed_figures"].append(figure)
            runner.write_manifest(path, batch)
        from experiments.analyze_network import analyze
        batch["active_figure"] = None
        batch["offline_network_analysis"] = "running"
        runner.write_manifest(path, batch)
        for figure in options:
            analyze(output / f"figure{figure}/manifest.json")
        batch["offline_network_analysis"] = "complete"
        if not args.keep_raw:
            from experiments.retain_results import compact
            for figure in options:
                compact(output / f"figure{figure}/manifest.json", apply=True)
        batch["status"] = "complete"
    except BaseException as error:
        batch["status"] = "failed"
        batch["error"] = f"{type(error).__name__}: {error}"
        raise
    finally:
        batch["updated_epoch"] = time.time()
        runner.write_manifest(path, batch)
    print(f"Saved {path}", flush=True)
    return batch


def options(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--servers", type=int, default=100)
    parser.add_argument("--clients", type=int, help="logical clients (default: servers)")
    parser.add_argument("--workers", type=int, default=10,
                        help="workers per backend, independent of packing (default: 10)")
    parser.add_argument("--server-cores", type=int)
    preflight = parser.add_mutually_exclusive_group()
    preflight.add_argument("--check-workload-preflight", action="store_true",
                           help="enable the optional matched packing screen for both figures")
    preflight.add_argument("--skip-workload-preflight", action="store_true",
                           help="explicitly skip the optional packing screen (already off by default)")
    parser.add_argument("--keep-raw", action="store_true",
                        help="retain raw rows/captures after both statistical and network analysis")
    parser.add_argument("--seeds", type=int, nargs="+", default=[201, 202, 203])
    parser.add_argument("--time-scale", default="auto")
    parser.add_argument("--phase-seconds", type=float, default=30)
    parser.add_argument("--warmup-seconds", type=float)
    parser.add_argument("--calibration-seconds", type=float, default=20)
    parser.add_argument("--client-exit-grace-seconds", type=float,
                        help="extra wall seconds beyond each client schedule/request drain; "
                             "default max(120s, 5%% of scheduled duration)")
    parser.add_argument("--capture-seconds", type=float, default=30)
    parser.add_argument("--capture-packets", type=int, default=100000)
    args = parser.parse_args(argv)
    if args.workers < 1:
        parser.error("workers must be positive")
    if not args.seeds or len(set(args.seeds)) != len(args.seeds) or min(args.seeds) < 0:
        parser.error("seeds must be distinct nonnegative integers")
    if args.capture_seconds <= 0:
        parser.error("capture-seconds must be positive")
    return args


if __name__ == "__main__":
    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    run(options())
