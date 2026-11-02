"""Sequential Figure 7 screening followed by fresh-seed confirmation."""

import argparse
import csv
import hashlib
import json
import math
from pathlib import Path
import random
import re
import subprocess
import sys
import time

from experiments import run_experiment as runner


POOLED = ["prequal", "c3", "linear"]
LOCAL = ["least_loaded", "ll_po2c", "yarp_po2c"]
KEYS = [
    "servers", "clients", "workers", "pool_size", "r_probe", "r_remove", "q_rif", "linear_lambda",
    "antagonist_multiplier", "antagonist_on_ms", "antagonist_off_ms", "probe_max_age_ms",
    "antagonist_pattern", "yarp_poll_ms", "wrr_report_ms",
    "time_scale", "paper_nominal_qps", "paper_servers", "request_timeout_ms",
    "probe_timeout_ms", "idle_probe_ms",
]
POOL_SETTINGS = [(.2, 1, .25), (.2, 2, 1), (.4, 2, 1), (.6, 2, .25), (.4, 3, 1),
                 (.6, 3, 1), (.8, 3, .25), (.6, 6, 1), (.8, 6, 1)]
QUANTILES = [0, .25, .5, .75, .9, 1]
LAMBDAS = [0, .1, .25, .5, .75, 1]
PATTERNS = [(200, 800), (2000, 8000), (10000, 40000),
            (2000, 2000), (500, 9500), (8000, 2000)]


class BudgetExpired(RuntimeError):
    pass


def identity(value):
    # A rate of 3 and a rate of 3.0 describe the same experiment.
    def normalized(item):
        if isinstance(item, dict):
            return {key: normalized(value) for key, value in item.items()}
        if isinstance(item, (list, tuple)):
            return [normalized(value) for value in item]
        return float(item) if isinstance(item, (int, float)) else item
    text = json.dumps(normalized(value), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def valid_pool(profile):
    servers = profile["servers"]
    return (2 <= profile["pool_size"] < servers
            and 0 < profile["r_probe"] <= servers and profile["r_remove"] >= 0
            and (1 - profile["pool_size"] / servers)
            * profile["r_probe"] - profile["r_remove"] > 0)


def pool_options(servers):
    options = []
    for fraction, probes, removal in POOL_SETTINGS:
        size = min(servers - 1, max(2, math.floor(fraction * servers)))
        probes = min(probes, servers)
        option = (size, probes, removal)
        if option not in options and valid_pool({
            "servers": servers, "pool_size": size, "r_probe": probes, "r_remove": removal,
        }):
            options.append(option)
    if not options:
        raise ValueError("no valid sweep pool combinations for this fleet")
    return options


class Sweep:
    def __init__(self, output, hours, resume=False, servers=None, config=None,
                 servers_per_core=None, client_cores=None, auto_fit=None,
                 server_cores=None, clients_per_cpu=None, client_multiplier=4):
        self.output = Path(output).resolve()
        self.path = self.output / "sweep.json"
        commit = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=runner.ROOT, text=True
        ).strip()
        if resume:
            self.state = json.loads(self.path.read_text())
            if self.state["budget_hours"] != hours:
                raise ValueError("resume must keep the original runtime budget")
            if self.state["source_commit"] != commit:
                raise ValueError("resume requires the same committed implementation")
            if "base" not in self.state:
                raise ValueError("legacy sweep lacks layout settings; use a new output directory")
            if servers is None:
                servers = self.state["base"]["servers"]
            if auto_fit is None:
                auto_fit = self.state["config_settings"].get("auto_fit", False)
            if servers_per_core is None and not auto_fit:
                servers_per_core = self.state["config_settings"].get("servers_per_core", 1)
            if client_cores is None:
                client_cores = self.state["config_settings"].get("client_cores", 1)
            if server_cores is None:
                server_cores = self.state["config_settings"].get("server_cores")
            if clients_per_cpu is None:
                clients_per_cpu = self.state["config_settings"].get("clients_per_cpu", 50)
        config = config or runner.ROOT / "experiments/configs/selection_rules_calibrated.yaml"
        options = ["--config", str(config), "--out", "unused"]
        if servers is not None:
            options += ["--servers", str(servers)]
        if servers_per_core is not None:
            options += ["--servers-per-core", str(servers_per_core)]
        if client_cores is not None:
            options += ["--client-cores", str(client_cores)]
        if auto_fit:
            options += ["--auto-fit"]
        if server_cores is not None:
            options += ["--server-cores", str(server_cores)]
        if clients_per_cpu is not None:
            options += ["--clients-per-cpu", str(clients_per_cpu)]
        defaults = runner.options(options)
        if defaults.auto_fit:
            sized = runner.options([
                *options, "--servers", str(defaults.servers),
                "--clients", str(defaults.clients * client_multiplier),
            ])
            sized.clients = defaults.clients
            defaults = sized
        if defaults.figure != "7":
            raise ValueError("Figure 7 sweep requires a Figure 7 config")
        settings = {key: str(value) if isinstance(value, Path) else value
                    for key, value in vars(defaults).items()}
        self.base = {key: getattr(defaults, key) for key in KEYS}
        self.base.update(q_rif=.75, linear_lambda=.5)
        if not valid_pool(self.base):
            raise ValueError("initial pool/rate settings are invalid for the configured fleet")
        if not 0 < defaults.allocation <= defaults.burst <= runner.backend_cpu_quota(defaults):
            raise ValueError("require 0 < allocation <= burst <= rounded 1/servers-per-core quota")
        topology = runner.experiment_placement(defaults)
        runner.check_cpu_quota(defaults)
        print("Warning: sweep CPU pinning and quotas do not provide exclusive cores.",
              file=sys.stderr, flush=True)
        pinning = {key: topology[key] for key in ("server_cpus", "client_cpus")}
        self.pools = pool_options(defaults.servers)
        if resume:
            if (identity(self.state["base"]) != identity(self.base)
                    or self.state["config_settings"] != settings):
                raise ValueError("resume requires the original experiment settings")
            if self.state["pinning"] != pinning:
                raise ValueError("resume requires the original server/client CPU pinning")
        else:
            self.output.mkdir(parents=True, exist_ok=False)
            self.state = {"budget_hours": hours, "source_commit": commit,
                          "base": self.base, "config_settings": settings, "pinning": pinning,
                          "elapsed_seconds": 0, "cells": {},
                          "calibrations": {}, "status": "screening", "selected": []}
        self.started = time.monotonic()
        self.previous_elapsed = self.state["elapsed_seconds"]
        self.deadline = self.started + hours * 3600 - self.previous_elapsed
        self.screen_deadline = self.started + hours * 3600 * .65 - self.previous_elapsed
        self.save()

    def save(self):
        self.state["elapsed_seconds"] = self.previous_elapsed + time.monotonic() - self.started
        runner.write_manifest(self.path, self.state)
        fields = ["id", "stage", "policy", "load", "seed", "status", *KEYS,
                  "p90_us", "p99_us", "requests", "failures", "timeouts",
                  "dispatch_delay_p99_us", "successful_mean_queue_us",
                  "client_cpu_seconds", "client_wall_seconds", "probes_sent"]
        with (self.output / "screen.csv").open("w") as stream:
            writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
            writer.writeheader()
            for record in self.state["cells"].values():
                writer.writerow({**record, **record["profile"], **record.get("summary", {})})

    def check_time(self, deadline, seconds):
        if time.monotonic() + seconds > deadline:
            raise BudgetExpired("remaining budget reserved for confirmation or cleanup")

    def cell(self, profile, policy, load, seed, stage, duration=20, warmup=5):
        if profile["servers"] != self.base["servers"] or not valid_pool(profile):
            raise ValueError("cell needs the sweep's fleet and valid pool/rate settings")
        key = identity([profile, policy, load, seed, duration, warmup])
        if key in self.state["cells"]:
            return self.state["cells"][key]
        limit = self.deadline if stage == "confirmation" else self.screen_deadline
        self.check_time(limit, duration + 180)
        directory = self.output / "cells" / key
        args = argparse.Namespace(**self.state["config_settings"])
        args.out = str(directory)
        for name, value in profile.items():
            setattr(args, name, value)
        args.repeats, args.repeat_seeds = 1, [seed]
        args.policies, args.loads, args.no_plot = [policy], [load], True
        args.phase_seconds, args.warmup_seconds = duration, warmup
        record = {"id": key, "stage": stage, "profile": profile, "policy": policy,
                  "load": load, "seed": seed, "path": str(directory), "status": "running"}
        print(f"{stage}: servers={args.servers} clients={args.clients} workers={args.workers} "
              f"policy={policy} load={load:g} seed={seed} cell={key}", flush=True)
        try:
            # Reuse only calibrations with identical hardware/workload controls.
            names = ["servers", "clients", "workers", "allocation", "burst",
                     "cost_mean", "cost_sd", "calibration_load", "history_ms",
                     "servers_per_core", "client_cores", "client_processes",
                     "client_logical_cpus"]
            controls = {name: getattr(args, name) for name in names}
            calibration_key = identity(controls)
            calibration = self.state["calibrations"].get(calibration_key)
            if calibration is None:
                self.check_time(limit, args.calibration_seconds + duration + 360)
                root = self.output / "calibrations" / calibration_key
                root.mkdir(parents=True, exist_ok=True)
                attempt = 0
                while (root / str(attempt)).exists():
                    attempt += 1
                root = root / str(attempt)
                root.mkdir()
                calibration = runner.calibrate(args, root, runner.experiment_placement(args))
                calibration["source_path"] = str(root)
                self.state["calibrations"][calibration_key] = calibration
                self.save()
            # An interrupted cell is preserved, never overwritten on resume.
            if directory.exists():
                path = directory / "manifest.json"
                old = json.loads(path.read_text()) if path.exists() else None
                if old is not None and old["status"] == "complete":
                    manifest = old
                else:
                    attempt = 1
                    while directory.with_name(f"{key}-retry{attempt}").exists():
                        attempt += 1
                    directory = directory.with_name(f"{key}-retry{attempt}")
                    args.out = str(directory)
                    record["path"] = str(directory)
                    manifest = runner.run(args, calibration)
            else:
                manifest = runner.run(args, calibration)
            with (directory / "summary.csv").open() as stream:
                record["summary"] = next(csv.DictReader(stream))
            trial = manifest["trials"][0]
            record["client_cpu_seconds"] = trial["client_cpu_seconds"]
            record["client_wall_seconds"] = trial["client_wall_seconds"]
            probes = 0
            for index in range(args.client_processes or args.clients):
                text = (directory / f"{policy}-{load * 100:g}-r0" / f"client-{index}.log").read_text()
                match = re.search(r"^probes\s+sent=(\d+)", text, re.MULTILINE)
                if match is None:
                    raise RuntimeError(f"missing probe statistics in client {index}: {directory}")
                probes += int(match.group(1))
            record["probes_sent"] = probes
            record["status"] = "complete"
        except BudgetExpired:
            raise
        except (RuntimeError, OSError, subprocess.SubprocessError) as error:
            record["status"], record["error"] = "failed", str(error)
            print(f"FAILED {key}: {error}", file=sys.stderr, flush=True)
        self.state["cells"][key] = record
        self.save()
        return record

    def profile(self, profile, policies=POOLED, loads=(.7, .9)):
        jobs = [(p, load) for p in policies for load in loads]
        random.Random(301).shuffle(jobs)
        for policy, load in jobs:
            self.cell(profile, policy, load, 301, "screen", 15, 3)

    def rows(self, profile, policy, load):
        return [r["summary"] for r in self.state["cells"].values()
                if r["status"] == "complete" and r["stage"] == "screen"
                and r["profile"] == profile and r["policy"] == policy and r["load"] == load]

    def mean_tail(self, profile, policy):
        rows = [self.rows(profile, policy, load) for load in (.7, .9)]
        if any(not group for group in rows):
            return math.inf
        return sum(float(row["p99_us"]) for group in rows for row in group) / sum(map(len, rows))

    def rank(self, profile):
        # Training objective only: both loads must beat both pooled comparators.
        ratios = []
        for load in (.7, .9):
            groups = [self.rows(profile, policy, load) for policy in POOLED]
            if any(not group for group in groups):
                return math.inf
            tails = [sum(float(r["p99_us"]) for r in group) / len(group) for group in groups]
            ratios.extend(tails[0] / max(1, value) for value in tails[1:])
        return max(ratios)

    def best(self, profiles, count=1):
        unique = {identity(profile): profile for profile in profiles}
        return sorted((p for p in unique.values() if math.isfinite(self.rank(p))),
                      key=self.rank)[:count]

    def screen(self):
        contexts = []
        for clients in (self.base["clients"] * factor for factor in (1, 2, 4)):
            for workers in dict.fromkeys((1, 2, self.base["workers"])):
                profile = {**self.base, "clients": clients, "workers": workers}
                self.profile(profile, POOLED + LOCAL)
                contexts.append(profile)
        contexts = self.best(contexts, 2)
        tuned = []
        for context in contexts:
            pools = []
            for size, probes, removal in self.pools:
                profile = {**context, "pool_size": size, "r_probe": probes, "r_remove": removal}
                self.profile(profile)
                pools.append(profile)
            # First choose common information settings by the worst pooled tail.
            profile = min(pools, key=lambda p: max(self.mean_tail(p, name) for name in POOLED))
            quantiles = [{**profile, "q_rif": q} for q in QUANTILES]
            for candidate in quantiles:
                self.profile(candidate, ["prequal"])
            profile = min(quantiles, key=lambda p: self.mean_tail(p, "prequal"))
            blends = [{**profile, "linear_lambda": value} for value in LAMBDAS]
            for candidate in blends:
                self.profile(candidate, ["linear"])
            profile = min(blends, key=lambda p: self.mean_tail(p, "linear"))
            self.profile(profile)
            tuned.append(profile)
        for context in tuned:
            self.profile({**context, "antagonist_multiplier": 1})
            # Cover every axis before spending the rest on cross-products.
            conditions = [(4, 2000, 8000), (16, 2000, 8000)]
            conditions += [(8, on, off) for on, off in PATTERNS]
            for multiplier, on, off in conditions:
                self.profile({**context, "antagonist_multiplier": multiplier,
                              "antagonist_on_ms": on, "antagonist_off_ms": off})
            for age in (100, 300, 1000):
                self.profile({**context, "probe_max_age_ms": age})
        for profile in self.candidates():
            self.profile(profile, POOLED + LOCAL, (1.1, 1.3, .5))
        # Seeded interactions test combinations, not just one-factor changes.
        rng = random.Random(643)
        for _ in range(16):
            if not tuned:
                break
            context = rng.choice(tuned)
            size, probes, removal = rng.choice(self.pools)
            on, off = rng.choice(PATTERNS)
            self.profile({**context, "pool_size": size, "r_probe": probes, "r_remove": removal,
                          "q_rif": rng.choice(QUANTILES), "linear_lambda": rng.choice(LAMBDAS),
                          "antagonist_multiplier": rng.choice((4, 8, 16)),
                          "antagonist_on_ms": on, "antagonist_off_ms": off})
        for context in tuned:
            for multiplier in (4, 8, 16):
                for on, off in PATTERNS:
                    self.profile({**context, "antagonist_multiplier": multiplier,
                                  "antagonist_on_ms": on, "antagonist_off_ms": off})

    def candidates(self):
        profiles = [record["profile"] for record in self.state["cells"].values()
                    if record["stage"] == "screen"]
        return self.best(profiles, 2)

    def confirm(self, seeds=(401, 402, 403), duration=55, warmup=5):
        if not self.state["selected"]:
            self.state["selected"] = self.candidates()
            self.save()
        for number, trained in enumerate(self.state["selected"]):
            # Keep the paper's Linear row at .5; test optimized Linear separately.
            profile = {**trained, "linear_lambda": .5}
            jobs = [(policy, load, seed) for policy in runner.POLICIES
                    for load in (.7, .9) for seed in seeds]
            random.Random(401).shuffle(jobs)
            records = []
            for policy, load, seed in jobs:
                records.append(self.cell(profile, policy, load, seed, "confirmation", duration, warmup))
            if all(record["status"] == "complete" for record in records):
                manifests = [json.loads((Path(r["path"]) / "manifest.json").read_text()) for r in records]
                manifest = manifests[0]
                manifest["trials"] = [m["trials"][0] for m in manifests]
                for trial, record in zip(manifest["trials"], records):
                    trial["repeat"] = seeds.index(record["seed"])
                manifest["settings"]["policies"] = runner.POLICIES
                manifest["settings"]["loads"] = [.7, .9]
                manifest["settings"]["repeats"] = len(seeds)
                manifest["settings"]["repeat_seeds"] = list(seeds)
                manifest["settings"]["no_plot"] = False
                manifest["settings"]["label"] = (
                    f"Held-out calibrated profile {number + 1}: "
                    f'{profile["servers"]} servers, '
                    f'{profile["clients"]} clients, {profile["workers"]} workers; '
                    f'Q_RIF={profile["q_rif"]:g}; Linear lambda=.5; '
                    f'{profile.get("antagonist_pattern", "exponential")} antagonist'
                )
                output = self.output / f"confirmation-{number + 1}"
                output.mkdir(exist_ok=True)
                manifest["settings"]["out"] = str(output)
                runner.write_manifest(output / "manifest.json", manifest)
                from metrics.analysis import analyze
                analyze(output / "manifest.json")
        # Finish both nine-policy panels before spending time on extra variants.
        for trained in self.state["selected"]:
            if trained["linear_lambda"] != .5:
                for load in (.7, .9):
                    for seed in seeds:
                        self.cell(trained, "linear", load, seed, "confirmation", duration, warmup)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True)
    parser.add_argument("--budget-hours", type=float, default=6)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--servers", type=int,
                        help="backend count (default: config, otherwise physical cores minus one)")
    parser.add_argument("--config", type=Path,
                        help="starting profile (default: selection_rules_calibrated.yaml)")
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
    sweep = Sweep(args.out, args.budget_hours, args.resume, args.servers, args.config,
                  args.servers_per_core, args.client_cores, args.auto_fit,
                  args.server_cores, args.clients_per_cpu)
    try:
        if not sweep.state["selected"]:
            try:
                sweep.screen()
            except BudgetExpired as error:
                print(f"Screening stopped: {error}", flush=True)
        if not sweep.candidates():
            raise RuntimeError("no complete matched pooled comparison; inspect failed cells")
        sweep.state["status"] = "confirming"
        sweep.save()
        sweep.confirm()
        sweep.state["status"] = (
            "complete_with_failures" if any(r["status"] == "failed"
                                          for r in sweep.state["cells"].values()) else "complete"
        )
    except BudgetExpired as error:
        sweep.state["status"] = "budget_exhausted"
        print(f"Sweep stopped: {error}", flush=True)
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError, KeyboardInterrupt) as error:
        sweep.state["status"], sweep.state["error"] = "failed", str(error)
        raise
    finally:
        sweep.save()
    print(f'Saved {sweep.path}; status={sweep.state["status"]}', flush=True)


if __name__ == "__main__":
    main()
