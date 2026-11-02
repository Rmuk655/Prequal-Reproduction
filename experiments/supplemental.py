"""Run independent, CPU-verified trials for Figures 8, 9 and Appendix A."""

import argparse
from collections import Counter
import copy
import csv
import json
import math
from pathlib import Path
import random
import statistics
import subprocess
import time

from experiments import run_experiment as runner
from experiments.sweep_figure7 import identity
from metrics import analysis


PROBE_RATES = [4, 2 * math.sqrt(2), 2, math.sqrt(2), 1, 1 / math.sqrt(2), .5]
QUANTILES = [0] + [.9 ** i for i in range(10, 0, -1)] + [.99, .999, 1]
LAMBDAS = [.769, .785, .801, .817, .834, .868, .886, .904, .922, .941, .960, .980, 1]
MAX_ATTEMPTS = 5


def prepare_resume(state, settings, commit, reviewed_source):
    previous = state["settings"]
    if ({k: v for k, v in previous.items() if k != "budget_hours"} !=
            {k: v for k, v in settings.items() if k != "budget_hours"} or
            settings["budget_hours"] < previous["budget_hours"]):
        raise ValueError("resume requires the same experiment settings and a nondecreasing budget")
    if state["source_commit"] != commit:
        if reviewed_source != state["source_commit"]:
            raise ValueError("changed source requires explicit --reviewed-resume-source OLD_COMMIT")
        state.setdefault("source_history", [state["source_commit"]]).append(commit)
        state["source_commit"] = commit
    state["settings"] = settings


def profiles():
    common = {"policy": "prequal", "slow_servers": 0, "q_rif": .75,
              "r_probe": 3, "r_remove": 1, "pool_size": 6,
              "linear_lambda": .5, "hcl_inclusive": False}
    result = [{**common, "figure": "8", "step": i, "target_cpu": 1.5,
               "r_probe": rate, "r_remove": .25, "pool_size": 4}
              for i, rate in enumerate(PROBE_RATES)]
    result += [{**common, "figure": "9", "step": i, "target_cpu": .75,
                "slow_servers": 5, "q_rif": q, "hcl_inclusive": inclusive}
               for inclusive in (False, True) for i, q in enumerate(QUANTILES)]
    result += [{**common, "figure": "10", "step": i, "target_cpu": .94,
                "slow_servers": 5, "policy": "linear", "linear_lambda": value}
               for i, value in enumerate(LAMBDAS)]
    return result


def summarize(manifest):
    trial = manifest["trials"][0]
    phase = trial["phases"][0]
    start, end = phase["start_s"] + trial["warmup_s"], phase["end_s"]
    records = [r for r in analysis.read_requests(trial["path"])
               if start * 1e6 <= int(r["scheduled_us"]) < end * 1e6]
    observed = [r for r in records if int(r["local_rif"]) >= 0]
    if not observed:
        raise RuntimeError("no selection-time pool observations")
    limits = [int(r["rif_limit"]) for r in observed if int(r["infinite_limit"]) == 0]
    cpu, rifs, cpu_hist = [], [], Counter()
    allocation = manifest["settings"]["allocation"]
    for server, began in enumerate(trial["server_starts_us"]):
        with (Path(trial["path"]) / f"server-{server}.csv").open() as stream:
            samples = [r for r in csv.DictReader(stream)
                       if start <= (began + int(r["elapsed_us"]) - trial["start_us"]) / 1e6 < end]
        if len(samples) < 2:
            raise RuntimeError(f"insufficient backend telemetry for server {server}")
        cpu.append((int(samples[-1]["cpu_us"]) - int(samples[0]["cpu_us"])) /
                   (int(samples[-1]["elapsed_us"]) - int(samples[0]["elapsed_us"])) / allocation)
        rifs.extend(int(r["rif"]) for r in samples)
        for before, after in zip(samples, samples[1:]):
            utilization = (int(after["cpu_us"]) - int(before["cpu_us"])) / (
                int(after["elapsed_us"]) - int(before["elapsed_us"])) / allocation * 100
            cpu_hist[math.floor(utilization / 5) * 5] += 1
    result = {
        **analysis.aggregate(records, end - start, manifest["deadline_us"]),
        "offered_qps": phase["qps"], "work_cpu_in_allocations": statistics.mean(cpu),
        "client_cpu_seconds": trial["client_cpu_seconds"],
        "client_wall_seconds": trial["client_wall_seconds"],
        "fallback_fraction": sum(int(r["pool_fallback"]) for r in observed) / len(observed),
        "selected_hot_fraction": sum(int(r["selected_hot"]) for r in observed) / len(observed),
        "infinite_limit_fraction": sum(int(r["infinite_limit"]) for r in observed) / len(observed),
        "mean_pool_occupancy": statistics.mean(int(r["pool_occupancy"]) for r in observed),
        "selected_latency_stale_fraction": statistics.mean(int(r["selected_latency_stale"]) for r in observed),
        "latency_rif_fallback_fraction": statistics.mean(int(r["latency_rif_fallback"]) for r in observed),
        "selected_zero_latency_fraction": statistics.mean(float(r["selected_latency_us"]) == 0 for r in observed),
    }
    slow = manifest["settings"].get("slow_servers", 0)
    if slow:
        split = len(cpu) - slow
        result["fast_cpu_percent"] = 100 * statistics.mean(cpu[:split])
        result["slow_cpu_percent"] = 100 * statistics.mean(cpu[split:])
        result["fast_request_fraction"] = statistics.mean(int(r["server"]) < split for r in records)
    for label, q in analysis.QUANTILES.items():
        result[f"rif_{label}"] = analysis.percentile(rifs, q)
        result[f"limit_{label}"] = analysis.percentile(limits, q) if limits else None
    histograms = {
        "rif": Counter(rifs), "limit": Counter(limits),
        "cpu_percent_bin": cpu_hist,
    }
    if len(limits) < len(observed):
        histograms["infinite_limit"] = Counter({1: len(observed) - len(limits)})
    return result, [{"signal": kind, "value": value, "count": count}
                    for kind, counts in histograms.items() for value, count in sorted(counts.items())]


def trial(args, directory, calibration, qps, seed, measurement, warmup, figure):
    path = directory / "manifest.json"
    if path.exists():
        manifest = json.loads(path.read_text())
        if manifest["status"] != "complete":
            raise RuntimeError(f"incomplete trial retained at {directory}; move it before resuming")
        return manifest
    directory.mkdir(parents=True, exist_ok=False)
    args = copy.deepcopy(args)
    args.phase_seconds, args.warmup_seconds, args.repeat_seeds = measurement + warmup, warmup, [seed]
    manifest = {
        "figure": figure, "status": "running", "independent_trial": True,
        "source_commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=runner.ROOT, text=True).strip(),
        "settings": {k: str(v) if isinstance(v, Path) else v for k, v in vars(args).items()},
        "calibration": calibration, "deadline_us": 5_000_000, "trials": [],
        "stationary_capacity_in_allocations": runner.expected_capacity(args) / args.allocation,
    }
    runner.write_manifest(path, manifest)
    try:
        phase = {"start_s": 0, "end_s": measurement + warmup, "policy": args.policy,
                 "load": args.target_cpu, "qps": qps}
        manifest["trials"].append(runner.trial(
            args, directory, runner.placement(args.servers), [phase],
            calibration["alpha_us"], 0, "measurement"))
        manifest["status"] = "complete"
    except BaseException as error:
        manifest["status"], manifest["error"] = "failed", str(error)
        raise
    finally:
        runner.write_manifest(path, manifest)
    return manifest


def write_reports(output, state):
    rows = [{**c["profile"], "seed": c["seed"], "status": c["status"], **c.get("summary", {})}
            for c in state["cells"].values()]
    if rows:
        fields = list(dict.fromkeys(key for row in rows for key in row))
        with (output / "summary.csv").open("w") as stream:
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)
    attempts = [{**c["profile"], "seed": c["seed"], "attempt": i + 1,
                 "manifest": attempt["manifest"], **attempt["summary"]}
                for c in state["cells"].values()
                for i, attempt in enumerate(c.get("attempts", []))]
    if attempts:
        fields = list(dict.fromkeys(key for row in attempts for key in row))
        with (output / "attempts.csv").open("w") as stream:
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            writer.writerows(attempts)
    distributions = [{**c["profile"], "seed": c["seed"], **row}
                     for c in state["cells"].values() for row in c.get("histograms", [])]
    if distributions:
        with (output / "distributions.csv").open("w") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(distributions[0]))
            writer.writeheader()
            writer.writerows(distributions)
    runner.write_manifest(output / "supplemental.json", state)


def cpu_frequencies(group, steps, maximum):
    import numpy as np
    counts = np.zeros((maximum // 5, steps))
    for cell in group:
        for row in cell["histograms"]:
            if row["signal"] == "cpu_percent_bin":
                counts[int(row["value"]) // 5, cell["profile"]["step"]] += int(row["count"])
    totals = counts.sum(axis=0)
    return np.divide(counts * 100, totals, out=np.zeros_like(counts), where=totals > 0)


def plot(output, state):
    import matplotlib.pyplot as plt
    from matplotlib.colors import LinearSegmentedColormap, LogNorm
    colors = {"p50": "#4488cc", "p90": "#55aa44", "p99": "#ee4444", "p999": "#aa55bb"}
    for figure in state["settings"]["figures"]:
        variants = (False, True) if figure == "9" else (False,)
        for inclusive in variants:
            group = [c for c in state["cells"].values() if c["status"] == "complete"
                     and c["profile"]["figure"] == figure
                     and c["profile"]["hcl_inclusive"] == inclusive]
            if not group:
                continue
            settings = [p for p in profiles() if p["figure"] == figure and p["hcl_inclusive"] == inclusive]
            steps = [p["step"] + 1 for p in settings]
            fig, axes = plt.subplots(4 if figure == "9" else 2, 1,
                                     figsize=(10, 10 if figure == "9" else 6), sharex=True)
            series = ("p99", "p999") if figure == "8" else ("p50", "p90", "p99")
            def points(key):
                return [statistics.mean(c["summary"][key] for c in group
                                        if c["profile"]["step"] == p["step"] and c["summary"][key] is not None)
                        if any(c["profile"]["step"] == p["step"] and c["summary"][key] is not None for c in group)
                        else float("nan") for p in settings]
            for name in series:
                y = [v / 1000 for v in points(name + "_us")]
                axes[0].plot(steps, y, marker=".", color=colors[name], label=name.replace("p999", "p99.9"))
                if figure == "9":
                    axes[1].plot(steps, y, marker=".", color=colors[name])
            axes[0].set_ylabel("Latency (ms)")
            axes[0].set_ylim(bottom=0)
            axes[0].legend(ncol=len(series), frameon=False, loc="upper right")
            rif_ax = axes[2] if figure == "9" else axes[1]
            for name in ("p50", "p90", "p99"):
                rif_ax.plot(steps, points("rif_" + name), marker=".", color=colors[name], label=name)
            if figure != "10":
                rif_ax.plot(steps, points("limit_p50"), color="black", linestyle="--",
                            marker="x", label="RIF limit (median)")
            rif_ax.set(ylabel="RIF", ylim=(0, None))
            rif_ax.legend(ncol=4, frameon=False, loc="upper right")
            if figure == "9":
                axes[1].set(yscale="log", ylabel="Latency (ms, log)")
                hist = Counter()
                for c in group:
                    for row in c["histograms"]:
                        if row["signal"] == "cpu_percent_bin":
                            hist[c["profile"]["step"], int(row["value"])] += int(row["count"])
                maximum = max(250, math.ceil((max((value for _, value in hist), default=0) + 5) / 50) * 50)
                import numpy as np
                image = cpu_frequencies(group, len(settings), maximum)
                cmap = LinearSegmentedColormap.from_list(
                    "cpu_frequency", ["#fffbea", "#ffdd00", "#ff9900", "#ee3300", "#990000"])
                heatmap = axes[3].imshow(
                    np.ma.masked_equal(image, 0), origin="lower", aspect="auto",
                    extent=(.5, len(settings) + .5, 0, maximum), cmap=cmap,
                    norm=LogNorm(vmin=.01, vmax=100))
                for cohort, color in (("fast", "#2266bb"), ("slow", "#882299")):
                    axes[3].plot(steps, points(cohort + "_cpu_percent"), color=color,
                                 marker=".", label=cohort + " mean")
                axes[3].legend(frameon=False, loc="upper left", fontsize=8)
                invalid = sorted({c["profile"]["step"] + 1 for c in group
                                  if not c["summary"]["cpu_target_met"]})
                axes[3].scatter(invalid, [maximum * .97] * len(invalid), marker="v",
                                color="black", s=18)
                axes[3].set_ylabel("CPU (% of allocation)")
                rif_ax.annotate("infinite limit at Q=1", (1, 1), xycoords="axes fraction",
                                ha="right", va="bottom", fontsize=8)
            labels = ([f"{p['r_probe']:.3g}" for p in settings] if figure == "8" else
                      [f"{p['q_rif']:.3g}" for p in settings] if figure == "9" else
                      [f"{p['linear_lambda']:.3f}" for p in settings])
            axes[-1].set_xticks(steps, labels, rotation=45 if figure == "9" else 0)
            if figure == "9":
                labels = [label + "\n" + (f"n={sum(c['profile']['step'] == p['step'] for c in group)}")
                          for label, p in zip(labels, settings)]
                axes[-1].set_xticks(steps, labels, rotation=45)
            axes[-1].set_xlabel({"8": "Probes / query", "9": "Q_RIF", "10": "Coefficient of RIF"}[figure])
            rejected = sum(not c["summary"]["cpu_target_met"] for c in group)
            fig.suptitle(f"Figure {figure} - {len(group)} independent trials, not a continuous ramp"
                         + ("; >= sensitivity" if inclusive else "")
                         + (f"; {rejected} trials outside CPU tolerance" if rejected else ""), fontsize=11)
            fig.tight_layout(rect=(0, 0, .90 if figure == "9" else 1, 1))
            if figure == "9":
                position = axes[3].get_position()
                color_ax = fig.add_axes([.91, position.y0, .012, position.height])
                fig.colorbar(heatmap, cax=color_ax, label="Samples per 5%-CPU bin (%)")
            analysis.save_plot(fig, output, f"figure{figure}" + ("-inclusive" if inclusive else ""))
            plt.close(fig)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--figures", nargs="+", choices=("8", "9", "10"), default=["8", "9", "10"])
    parser.add_argument("--seeds", nargs="+", type=int, default=[801, 802, 803])
    parser.add_argument("--measurement-seconds", type=float, default=90)
    parser.add_argument("--warmup-seconds", type=float, default=10)
    parser.add_argument("--budget-hours", type=float, default=6)
    parser.add_argument("--smoke", action="store_true", help="representative points plus both Figure 9 endpoints")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--reviewed-resume-source", help="previous commit explicitly reviewed for compatible resumption")
    args = parser.parse_args(argv)
    if (not all(math.isfinite(v) for v in (args.measurement_seconds, args.warmup_seconds, args.budget_hours))
            or args.measurement_seconds < 1 or args.warmup_seconds < 0 or not 0 < args.budget_hours <= 24
            or any(seed < 0 for seed in args.seeds) or len(set(args.seeds)) != len(args.seeds)
            or len(set(args.figures)) != len(args.figures)):
        parser.error("invalid durations, budget, seeds or figures")
    output = args.out.resolve()
    settings = {k: v for k, v in vars(args).items()
                if k not in ("out", "resume", "reviewed_resume_source")}
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=runner.ROOT, text=True).strip()
    if args.resume:
        state = json.loads((output / "supplemental.json").read_text())
        prepare_resume(state, settings, commit, args.reviewed_resume_source)
    else:
        output.mkdir(parents=True, exist_ok=False)
        state = {"source_commit": commit, "settings": settings, "cells": {}, "profiles": {},
                 "calibrations": {}, "elapsed_seconds": 0, "status": "calibrating"}
    began, previous = time.monotonic(), state["elapsed_seconds"]
    deadline = began + args.budget_hours * 3600 - previous
    def save():
        state["elapsed_seconds"] = previous + time.monotonic() - began
        write_reports(output, state)
    def check_time(seconds):
        if time.monotonic() + seconds > deadline:
            raise TimeoutError("supplemental batch runtime budget exhausted; partial results retained")
    base = runner.options(["--config", str(runner.ROOT / "experiments/configs/selection_rules_calibrated.yaml"),
                           "--servers", "10", "--pool-size", "6",
                           "--out", str(output), "--routing-diagnostics"])
    base.clients = base.servers = base.workers = 10
    base.retain_latency = base.work_conserving = True
    base.antagonist_pattern, base.antagonist_multiplier = "exponential", 8
    base.antagonist_on_ms, base.antagonist_off_ms = 2000, 8000
    selected = [p for p in profiles() if p["figure"] in args.figures]
    if args.smoke:
        selected = [p for p in selected if p["step"] in (
            (6,) if p["figure"] == "8" else (0, 13) if p["figure"] == "9" else (0,))]
    try:
        state.pop("error", None)
        for slow in sorted({p["slow_servers"] for p in selected}):
            if str(slow) not in state["calibrations"]:
                check_time(base.calibration_seconds + 60)
                base.slow_servers = slow
                root = output / f"calibration-{slow}"
                root.mkdir()
                state["calibrations"][str(slow)] = runner.calibrate(base, root, runner.placement(10))
                save()
        jobs = [(p, seed) for p in selected for seed in args.seeds]
        random.Random(809).shuffle(jobs)
        state["status"] = "running"
        for profile, seed in jobs:
            key = identity([profile, seed])
            if key in state["cells"]:
                saved = state["cells"][key]
                if saved["status"] == "complete" and saved["summary"]["cpu_target_met"]:
                    continue
                if len(saved.get("attempts", [])) >= MAX_ATTEMPTS:
                    continue
            print(f"Supplemental figure={profile['figure']} step={profile['step'] + 1} "
                  f"inclusive={profile['hcl_inclusive']} seed={seed}", flush=True)
            config = copy.deepcopy(base)
            for name, value in profile.items():
                setattr(config, name, value)
            calibration = state["calibrations"][str(profile["slow_servers"])]
            profile_key = identity(profile)
            if profile_key not in state["profiles"]:
                state["profiles"][profile_key] = {"qps": calibration["nominal_qps"] * profile["target_cpu"],
                                                  "pilots": []}
            control = state["profiles"][profile_key]
            while not control.get("ready") and len(control["pilots"]) < 3:
                check_time(60 + args.measurement_seconds + args.warmup_seconds)
                directory = output / "pilots" / profile_key / str(len(control["pilots"]))
                manifest = trial(config, directory, calibration, control["qps"], 1101, 20, 5, profile["figure"])
                summary, _ = summarize(manifest)
                actual = summary["work_cpu_in_allocations"]
                if actual <= 0:
                    raise RuntimeError("CPU calibration observed no work")
                control["pilots"].append({"qps": control["qps"], "actual_cpu": actual,
                                          "manifest": str(directory / "manifest.json")})
                control["ready"] = abs(actual - profile["target_cpu"]) <= .05
                if not control["ready"]:
                    control["qps"] *= profile["target_cpu"] / actual
                save()
            if not control["ready"]:
                print("CPU pilot target not reached; measurement-seed CPU verification and "
                      "bounded retries are required", flush=True)
            cell = state["cells"].setdefault(key, {
                "profile": profile, "seed": seed, "status": "adjusting_cpu", "attempts": []})
            cell["status"] = "adjusting_cpu"
            while len(cell["attempts"]) < MAX_ATTEMPTS:
                check_time(args.measurement_seconds + args.warmup_seconds + 45)
                previous_attempt = cell["attempts"][-1] if cell["attempts"] else None
                qps = (previous_attempt["summary"]["offered_qps"] * profile["target_cpu"] /
                       previous_attempt["summary"]["work_cpu_in_allocations"]
                       if previous_attempt else control["qps"])
                directory = output / "cells" / key / str(len(cell["attempts"]))
                manifest = trial(config, directory, calibration, qps, seed,
                                 args.measurement_seconds, args.warmup_seconds, profile["figure"])
                summary, histograms = summarize(manifest)
                actual = summary["work_cpu_in_allocations"]
                if actual <= 0:
                    raise RuntimeError("CPU measurement observed no work")
                summary["cpu_target_met"] = abs(actual - profile["target_cpu"]) <= .05
                summary["pilot_target_met"] = control["ready"]
                with (directory / "histograms.csv").open("w") as stream:
                    writer = csv.DictWriter(stream, fieldnames=["signal", "value", "count"])
                    writer.writeheader()
                    writer.writerows(histograms)
                cell["attempts"].append({"summary": summary, "histograms": histograms,
                                         "manifest": str(directory / "manifest.json")})
                cell.update(summary=summary, histograms=histograms,
                            manifest=str(directory / "manifest.json"))
                if summary["cpu_target_met"] or len(cell["attempts"]) == MAX_ATTEMPTS:
                    cell["status"] = "complete"
                else:
                    print(f"CPU target deviation retained; retrying with CPU-adjusted QPS: "
                          f"target={profile['target_cpu']}, actual={actual:.3f}", flush=True)
                save()
                if cell["status"] == "complete":
                    break
            if len(state["cells"]) % 6 == 0:
                plot(output, state)
        plot(output, state)
        state["status"] = ("complete" if all(c["status"] == "complete" and c["summary"]["cpu_target_met"]
                                           for c in state["cells"].values()) else "complete_with_deviations")
    except TimeoutError as error:
        state["status"], state["error"] = "budget_exhausted", str(error)
        print(str(error), flush=True)
        plot(output, state)
    except BaseException as error:
        state["status"], state["error"] = "failed", str(error)
        raise
    finally:
        save()
    print(f"Saved {output / 'supplemental.json'}; status={state['status']}", flush=True)


if __name__ == "__main__":
    main()
