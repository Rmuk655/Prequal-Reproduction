"""Compare antagonist shapes at matched expected loss, then confirm on fresh seeds."""

import argparse
import csv
import json
import math
from pathlib import Path
import random
import re
import subprocess

from experiments import run_experiment as runner
from experiments.sweep_figure7 import BudgetExpired, LOCAL, POOLED, Sweep
from metrics.analysis import percentile


def profiles(base):
    families = []
    for cycle in (2000, 10000):
        group = []
        for shape in runner.ANTAGONIST_PATTERNS:
            on, off = cycle // 5, cycle * 4 // 5
            if shape in ("taper", "ramp"):
                on, off = cycle * 2 // 5, cycle * 3 // 5
            elif shape == "poisson":
                off = round(on / -math.log(.8))
            group.append({**base, "q_rif": .5, "linear_lambda": .5,
                          "antagonist_multiplier": 8, "antagonist_pattern": shape,
                          "antagonist_on_ms": on, "antagonist_off_ms": off,
                          "yarp_poll_ms": 0})
        families.append(group)
    return families


def uncensored(driver, profile):
    # Do not promote timeout-ceiling ties as successful screening results.
    for policy in POOLED + LOCAL:
        for load in (.7, .9):
            rows = driver.rows(profile, policy, load)
            if not rows or any(float(row["p99_us"]) >= 5_000_000 or
                               int(row["failures"]) >= .01 * int(row["requests"])
                               for row in rows):
                return False
    return True


def write_capacity(driver):
    fields = ["id", "stage", "pattern", "policy", "load", "seed",
              "expected_available_in_allocations", "sampled_available_in_allocations",
              "work_cpu_in_allocations", "backend_rif_p99",
              "probe_sent", "probe_received", "probe_failed"]
    with (driver.output / "capacity.csv").open("w") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for record in driver.state["cells"].values():
            if record["status"] != "complete":
                continue
            manifest = json.loads((Path(record["path"]) / "manifest.json").read_text())
            trial = manifest["trials"][0]
            phase = trial["phases"][0]
            allocation = manifest["settings"]["allocation"]
            available, cpu, rifs = [], [], []
            for server, began in enumerate(trial["server_starts_us"]):
                path = Path(trial["path"]) / f"server-{server}.csv"
                with path.open() as backend:
                    rows = [r for r in csv.DictReader(backend)
                            if phase["start_s"] + trial["warmup_s"] <=
                            (began + int(r["elapsed_us"]) - trial["start_us"]) / 1e6 <
                            phase["end_s"]]
                if len(rows) < 2:
                    raise RuntimeError(f"insufficient capacity telemetry: {path}")
                available.append(sum(float(r["available"]) for r in rows) / len(rows) / allocation)
                cpu.append((int(rows[-1]["cpu_us"]) - int(rows[0]["cpu_us"])) /
                           (int(rows[-1]["elapsed_us"]) - int(rows[0]["elapsed_us"])) / allocation)
                rifs.extend(int(r["rif"]) for r in rows)
            sent = received = failed = 0
            settings = manifest["settings"]
            for client in range(settings.get("client_processes") or settings["clients"]):
                path = Path(trial["path"]) / f"client-{client}.log"
                text = path.read_text()
                sent_match = re.search(r"^probes\s+sent=(\d+)", text, re.MULTILINE)
                reply = re.search(r"^probe_replies received=(\d+) failed=(\d+)", text, re.MULTILINE)
                if sent_match is None or reply is None:
                    raise RuntimeError(f"missing probe counters: {path}")
                sent += int(sent_match[1])
                received += int(reply[1])
                failed += int(reply[2])
            writer.writerow({
                "id": record["id"], "stage": record["stage"],
                "pattern": record["profile"]["antagonist_pattern"],
                "policy": record["policy"], "load": record["load"], "seed": record["seed"],
                "expected_available_in_allocations": manifest["stationary_capacity_in_allocations"],
                "sampled_available_in_allocations": sum(available) / len(available),
                "work_cpu_in_allocations": sum(cpu) / len(cpu),
                "backend_rif_p99": percentile(rifs, .99),
                "probe_sent": sent, "probe_received": received, "probe_failed": failed,
            })


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True)
    parser.add_argument("--budget-hours", type=float, default=6)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--servers", type=int,
                        help="backend count (default: available physical cores minus one)")
    parser.add_argument("--servers-per-core", type=int,
                        help="backends per core; >1 requires user systemd CPU quotas")
    parser.add_argument("--client-cores", type=int, help="physical cores reserved for clients")
    parser.add_argument("--auto-fit", action="store_true", default=None,
                        help="fit requested servers after reserving client CPUs")
    parser.add_argument("--server-cores", type=int, help="backend core budget for --auto-fit")
    parser.add_argument("--clients-per-cpu", type=int,
                        help="logical clients per client CPU in --auto-fit (default: 50)")
    args = parser.parse_args(argv)
    if not math.isfinite(args.budget_hours) or not 0 < args.budget_hours <= 6:
        parser.error("budget-hours must be in (0,6]")
    driver = Sweep(args.out, args.budget_hours, args.resume, args.servers,
                   servers_per_core=args.servers_per_core, client_cores=args.client_cores,
                   auto_fit=args.auto_fit, server_cores=args.server_cores,
                   clients_per_cpu=args.clients_per_cpu, client_multiplier=1)
    families = profiles(driver.base)
    try:
        try:
            if not driver.state["selected"]:
                jobs = [(profile, 60 if index == 0 else 90)
                        for index, group in enumerate(families) for profile in group]
                random.Random(509).shuffle(jobs)
                try:
                    for profile, duration in jobs:
                        cells = [(policy, load) for policy in POOLED + LOCAL for load in (.7, .9)]
                        random.Random(501).shuffle(cells)
                        for policy, load in cells:
                            driver.cell(profile, policy, load, 501, "screen", duration, 10)
                except BudgetExpired as error:
                    print(f"Shape screening stopped: {error}", flush=True)
                driver.state["selected"] = [
                    chosen for group in families
                    for chosen in driver.best([p for p in group if uncensored(driver, p)])
                ]
                driver.save()
            if driver.state["selected"]:
                driver.state["status"] = "confirming"
                driver.save()
                driver.confirm(seeds=(601, 602, 603), duration=90, warmup=10)
                driver.state["status"] = (
                    "complete_with_failures" if any(r["status"] == "failed"
                                                  for r in driver.state["cells"].values())
                    else "complete"
                )
            else:
                driver.state["status"] = "no_uncensored_confirmation"
                print("No complete uncensored shape profile; all screening results retained.", flush=True)
        except BudgetExpired as error:
            driver.state["status"] = "budget_exhausted"
            print(f"Shape sweep stopped: {error}", flush=True)
        write_capacity(driver)
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError, KeyboardInterrupt) as error:
        driver.state["status"], driver.state["error"] = "failed", str(error)
        raise
    finally:
        driver.save()
    print(f"Saved {driver.path}; status={driver.state['status']}", flush=True)


if __name__ == "__main__":
    main()
