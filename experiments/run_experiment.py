"""Run real client/server processes and preserve raw data for Figures 6 and 7."""

import argparse
import copy
import csv
import importlib.util
import json
import math
import os
from pathlib import Path
import random
import resource
import signal
import socket
import statistics
import struct
import subprocess
import sys
import time
import uuid

import yaml

# Run as `python experiments/run_experiment.py`, the repo root is not on sys.path;
# add it so the `experiments.*` imports below resolve.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


ROOT = Path(__file__).resolve().parents[1]
RAMP_LOADS = [.75, .83, .93, 1.03, 1.14, 1.27, 1.41, 1.57, 1.74]
SHARED_RAMP_LOADS = [.25, .35, .5, .7, .8, 1, 1.2, 1.4, 1.6]
POLICIES = [
    "random", "round_robin", "wrr", "least_loaded_random", "ll_po2c",
    "yarp_po2c", "linear", "c3", "prequal",
]
LL_POLICIES = {"least_loaded", "least_loaded_cyclic", "least_loaded_random"}
ANTAGONIST_PATTERNS = ("exponential", "periodic", "taper", "ramp", "poisson")


def constrained_capacity(args):
    return args.burst / args.antagonist_multiplier if args.antagonist_multiplier else args.allocation


def expected_work_cost(args):
    if not args.cost_sd:
        return args.cost_mean
    a = (1 - args.cost_mean) / args.cost_sd
    probability = .5 * math.erfc(a / math.sqrt(2))
    return args.cost_mean + args.cost_sd * math.exp(-a * a / 2) / math.sqrt(2 * math.pi) / probability


def scaled_timings(args, nominal_qps):
    """Resolve reference-time settings once; CPU units and per-query budgets stay unchanged."""
    effective = copy.deepcopy(args)
    factor = (args.paper_nominal_qps / args.paper_servers / (nominal_qps / args.servers)
              if args.time_scale == "auto" else float(args.time_scale))
    if not math.isfinite(factor) or not 0 < factor <= 86400:
        raise ValueError("resolved time scale must be finite and in (0,86400]")
    effective.control_time_scale = factor
    seconds = ("phase_seconds", "warmup_seconds", "calibration_seconds")
    milliseconds = ("antagonist_on_ms", "antagonist_off_ms", "history_ms",
                    "probe_max_age_ms", "probe_timeout_ms", "idle_probe_ms", "request_timeout_ms")
    for key in seconds:
        setattr(effective, key, getattr(args, key) * factor)
    for key in milliseconds:
        value = getattr(args, key)
        scaled = max(1, math.ceil(value * factor)) if value else 0
        if scaled > 86400000:
            raise ValueError(f"scaled {key} exceeds the supported one-day limit")
        setattr(effective, key, scaled)
    # Zero means derive the interval from actual QPS and the already-scaled
    # idle allowance. Scaling that result again would double-count dilution.
    for key in ("wrr_report_ms", "yarp_poll_ms"):
        value = getattr(args, key)
        if value:
            setattr(effective, key, value * factor)
            if getattr(effective, key) > 86400000:
                raise ValueError(f"scaled {key} exceeds the supported one-day limit")
    return effective, {
        "factor": factor, "mode": args.time_scale,
        "reference_nominal_qps": args.paper_nominal_qps,
        "reference_servers": args.paper_servers,
        "basis": "per-server nominal work throughput; Figure 6 QPS anchor, not published Figure 7 QPS",
        "derived_poll_intervals_scaled_twice": False,
        "unchanged_physical_timers": "cgroup quota period, OS startup/cleanup safeguards, metrics cadence",
    }


def expected_capacity(args):
    constrained = constrained_capacity(args)
    fraction = args.antagonist_on_ms / (args.antagonist_on_ms + args.antagonist_off_ms)
    if args.antagonist_pattern in ("taper", "ramp"):
        fraction *= .5
    elif args.antagonist_pattern == "poisson":
        fraction = -math.expm1(-args.antagonist_on_ms / args.antagonist_off_ms)
    return args.burst - (args.burst - constrained) * fraction


def physical_cores():
    groups = {}
    for cpu in sorted(os.sched_getaffinity(0)):
        base = Path(f"/sys/devices/system/cpu/cpu{cpu}/topology")
        key = (int((base / "physical_package_id").read_text()), int((base / "core_id").read_text()))
        groups.setdefault(key, []).append(cpu)
    return list(groups.values())


def placement(servers, servers_per_core=1, client_cores=1):
    cores = physical_cores()
    needed = math.ceil(servers / servers_per_core)
    if len(cores) < needed + client_cores:
        raise ValueError(f"{servers} servers need {needed + client_cores} available physical cores "
                         f"including {client_cores} client cores")
    client_cpus = [cpu for core in cores[-client_cores:] for cpu in core[:2]]
    return {"server_cpus": [cores[i // servers_per_core][0] for i in range(servers)],
            "client_cpus": client_cpus, "physical_cores": cores,
            "clients_share_one_physical_core": client_cores == 1,
            "servers_per_core": servers_per_core, "client_cores": client_cores}


def experiment_placement(args):
    cores = physical_cores()
    if getattr(args, "allow_shared_cores", False) and len(cores) < (
        math.ceil(args.servers / args.servers_per_core) + args.client_cores
    ):
        if not cores:
            raise ValueError("no CPUs are available in the runner affinity mask")
        return {
            "server_cpus": [cores[i % len(cores)][0] for i in range(args.servers)],
            "client_cpus": cores[-1][:2], "physical_cores": cores,
            "clients_share_one_physical_core": True, "shared_core_fallback": True,
            "available_physical_cores": len(cores), "exclusive_cores": False,
            "servers_per_core": args.servers_per_core, "client_cores": args.client_cores,
        }
    topology = placement(args.servers, args.servers_per_core, args.client_cores)
    if args.auto_fit:
        topology["client_cpus"] = topology["client_cpus"][:args.client_logical_cpus]
    topology["exclusive_cores"] = False
    return topology


def automatic_count(value):
    return None if value == "auto" else int(value)


def automatic_capacity(value):
    return None if value == "auto" else float(value)


def backend_cpu_quota(args):
    quota = (10000 // args.servers_per_core) / 10000
    if quota <= 0:
        raise ValueError("servers-per-core exceeds supported CPU quota precision")
    return quota


def resolve_layout(args):
    if getattr(args, "allow_shared_cores", False) and (
        args.auto_fit or args.servers_per_core != 1 or args.client_cores not in (None, 1)
    ):
        raise ValueError("--allow-shared-cores is a CI-only fallback; do not combine it with "
                         "--auto-fit, --servers-per-core or multiple client cores")
    if args.servers_per_core < 1 or (args.client_cores is not None and args.client_cores < 1):
        raise ValueError("servers-per-core and client-cores must be positive")
    if args.clients_per_cpu < 1:
        raise ValueError("clients-per-cpu must be positive")
    if args.server_cores is not None and (not args.auto_fit or args.server_cores < 1):
        raise ValueError("server-cores must be positive and requires --auto-fit")
    if args.auto_fit and args.servers_per_core != 1:
        raise ValueError("--auto-fit calculates packing; do not also set --servers-per-core")
    if args.servers is None:
        args.servers = (len(physical_cores()) - (args.client_cores or 1)
                        - int(args.auto_fit)) * args.servers_per_core
        if args.auto_fit or getattr(args, "allow_shared_cores", False):
            args.servers = max(3, args.servers)
    if args.servers < 3:
        raise ValueError("need at least three servers and one separate physical core for clients")
    if args.clients is None:
        args.clients = args.servers
    args.client_logical_cpus = None
    if args.auto_fit:
        cores = physical_cores()
        if args.client_cores is None:
            args.client_cores = 1
        reserved = cores[-args.client_cores:]
        args.client_logical_cpus = min(
            max(1, math.ceil(args.clients / args.clients_per_cpu)),
            sum(len(core[:2]) for core in reserved),
        )
        available = len(cores) - args.client_cores - 1
        if available < 1 or (args.server_cores is not None and args.server_cores > available):
            raise ValueError(f"only {max(0, available)} backend physical cores remain after "
                             "reserving client cores and one core for other work; "
                             "reduce reserved cores or the backend core budget")
        if args.server_cores is None:
            args.server_cores = available
        args.servers_per_core = math.ceil(args.servers / args.server_cores)
    elif args.client_cores is None:
        args.client_cores = 1
    if args.workers is None:
        args.workers = 10
    if args.client_processes is None and (args.servers_per_core > 1 or args.auto_fit):
        args.client_processes = min(args.clients, args.client_logical_cpus or args.client_cores)
    if args.allocation is None:
        args.allocation = .25 * backend_cpu_quota(args)
    if args.burst is None:
        args.burst = backend_cpu_quota(args)
    if args.r_probe is None:
        args.r_probe = min(3, args.servers)
    if args.r_remove is None:
        args.r_remove = min(1, (args.servers - 2) * args.r_probe / args.servers / 2)
    if not (math.isfinite(args.r_probe) and 0 < args.r_probe <= args.servers
            and math.isfinite(args.r_remove) and args.r_remove >= 0):
        raise ValueError("probe rate must be in (0,servers] and removal rate nonnegative")
    if not math.isfinite(args.pool_fraction) or not 0 < args.pool_fraction < 1:
        raise ValueError("pool-fraction must be in (0,1)")
    if args.pool_size is None:
        target = max(4, math.floor(args.servers * args.pool_fraction))
        size = min(args.servers - 1, max(2, target))
        while size >= 2 and (1 - size / args.servers) * args.r_probe - args.r_remove <= 0:
            size -= 1
        if size < 2:
            raise ValueError("no valid automatic pool for these probe/removal rates")
        args.pool_size = size
    if args.loads is None:
        args.loads = (list(SHARED_RAMP_LOADS if args.servers_per_core > 1 else RAMP_LOADS)
                      if args.figure == "6" else [.7, .9] if args.figure == "7" else [.5])
    if args.repeats is None:
        args.repeats = 3 if args.figure == "6" else 1
    if args.time_scale is None:
        args.time_scale = "auto" if args.figure in ("6", "7") else "1"
    args.control_time_scale = 1.
    return args


def quota_command(unit, quota):
    return ["systemd-run", "--user", "--quiet", "--wait", "--pipe", "--collect",
            f"--unit={unit}", f"--property=CPUQuota={quota * 100:.2f}%",
            "--property=CPUQuotaPeriodSec=100ms", "--property=CPUAccounting=yes",
            "--property=KillMode=control-group", "--property=TimeoutStopSec=5s"]


def check_cpu_quota(args):
    if args.servers_per_core == 1:
        return
    controllers = Path("/sys/fs/cgroup/cgroup.controllers")
    if not controllers.is_file() or "cpu" not in controllers.read_text().split():
        raise RuntimeError("shared-core mode requires cgroup v2 with the CPU controller")
    unit = f"prequal-check-{uuid.uuid4().hex}"
    script = (
        "import json\n"
        "from pathlib import Path\n"
        "group = next(line[3:] for line in Path('/proc/self/cgroup').read_text().splitlines() "
        "if line.startswith('0::'))\n"
        "print(json.dumps((Path('/sys/fs/cgroup') / group.lstrip('/') / 'cpu.max').read_text().split()))\n"
    )
    quota = backend_cpu_quota(args)
    try:
        result = subprocess.run(
            [*quota_command(unit, quota), sys.executable, "-c", script],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError(f"cannot verify user systemd CPU quota: {error}") from error
    if result.returncode:
        raise RuntimeError(f"user systemd CPU quota unavailable: {result.stderr.strip()}")
    maximum = json.loads(result.stdout)
    if (maximum[0] == "max" or int(maximum[1]) <= 0
            or abs(int(maximum[0]) / int(maximum[1]) - quota) > 1e-5):
        raise RuntimeError(f"user systemd did not enforce the requested CPU quota: {maximum}")


def receive_exact(conn, size):
    data = b""
    while len(data) < size:
        chunk = conn.recv(size - len(data))
        if not chunk:
            raise RuntimeError("backend closed RPC connection")
        data += chunk
    return data


def rpc(port, msg_type, response_type):
    with socket.create_connection(("127.0.0.1", port), timeout=1) as conn:
        before = time.monotonic_ns() // 1000
        conn.sendall(struct.pack("!BQI", msg_type, 1, 0))
        kind, request_id, size = struct.unpack("!BQI", receive_exact(conn, 13))
        if kind != response_type or request_id != 1 or size > 1024:
            raise RuntimeError("unexpected backend response")
        data = receive_exact(conn, size)
        after = time.monotonic_ns() // 1000
        return data, (before + after) // 2


def write_manifest(path, manifest):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(manifest, indent=2) + "\n")
    temporary.replace(path)


class Processes:
    def __init__(self, client_shutdown_seconds=300):
        self.children = []
        self.client_children = []
        self.client_shutdown_seconds = client_shutdown_seconds
        self.logs = []
        self.units = []

    def launch(self, args, cpus, log, cpu_quota=None):
        stream = Path(log).open("w")
        self.logs.append(stream)
        command = ["taskset", "-c", ",".join(map(str, cpus)), *map(str, args)]
        if cpu_quota is not None:
            unit = f"prequal-backend-{uuid.uuid4().hex}"
            self.units.append((unit, Path(log), cpu_quota))
            command = [*quota_command(unit, cpu_quota), *command]
        child = subprocess.Popen(command, stdout=stream, stderr=subprocess.STDOUT)
        self.children.append(child)
        if Path(args[0]).name == "workload_generator":
            self.client_children.append(child)
        return child, command

    def quota_snapshot(self, unit, quota):
        group = subprocess.check_output(
            ["systemctl", "--user", "show", unit, "--property=ControlGroup", "--value"],
            text=True, timeout=10,
        ).strip()
        if not group or not group.startswith("/"):
            raise RuntimeError(f"missing CPU cgroup for {unit}")
        directory = Path("/sys/fs/cgroup") / group.lstrip("/")
        maximum = (directory / "cpu.max").read_text().split()
        if maximum[0] == "max" or abs(int(maximum[0]) / int(maximum[1]) - quota) > 1e-5:
            raise RuntimeError(f"CPU quota was not enforced for {unit}: {maximum}")
        stat = dict(line.split() for line in (directory / "cpu.stat").read_text().splitlines())
        pids = [int(value) for value in (directory / "cgroup.procs").read_text().split()]
        return {"unit": unit, "cgroup": group, "cpu_max": maximum,
                "cpu_stat": {key: int(value) for key, value in stat.items()},
                "sample_monotonic_us": time.monotonic_ns() // 1000,
                "affinity": {str(pid): sorted(os.sched_getaffinity(pid)) for pid in pids}}

    def stop_children(self, children, seconds):
        # Only children launched by this experiment are ever signalled.
        for child in children:
            if child.poll() is None:
                child.terminate()
        deadline = time.monotonic() + seconds
        for child in children:
            try:
                child.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                print(f"Warning: child PID {child.pid} did not exit within {seconds:.1f}s "
                      "after SIGTERM; sending SIGKILL. Check client CSV .tmp files.",
                      file=sys.stderr, flush=True)
                child.kill()
                child.wait(timeout=5)

    def close(self):
        self.stop_children(self.client_children, self.client_shutdown_seconds)
        error = None
        for unit, log, quota in self.units:
            try:
                write_manifest(log.with_suffix(".cgroup.json"), self.quota_snapshot(unit, quota))
            except (OSError, RuntimeError, subprocess.SubprocessError) as failure:
                error = failure
        if self.units:
            try:
                subprocess.run(["systemctl", "--user", "stop", *[u for u, _, _ in self.units]],
                               check=True, capture_output=True, text=True, timeout=30)
            except (OSError, subprocess.SubprocessError) as failure:
                error = failure
                try:
                    subprocess.run(
                        ["systemctl", "--user", "kill", "--kill-whom=all", "--signal=KILL",
                         *[u for u, _, _ in self.units]],
                        check=True, capture_output=True, text=True, timeout=10,
                    )
                except (OSError, subprocess.SubprocessError) as kill_failure:
                    error = kill_failure
        self.stop_children([child for child in self.children if child not in self.client_children], 10)
        for stream in self.logs:
            stream.close()
        if error is not None:
            raise RuntimeError(f"CPU quota accounting/cleanup failed: {error}") from error

    def __enter__(self):
        return self

    def __exit__(self, exception_type, exception, traceback):
        try:
            self.close()
        except (RuntimeError, OSError, subprocess.SubprocessError) as error:
            if exception is None:
                raise
            print(f"Warning: experiment cleanup also failed: {error}",
                  file=sys.stderr, flush=True)


def start_servers(args, directory, topology, processes, antagonist=True, seed=None):
    endpoints, starts, commands = [], [], []
    for i, cpu in enumerate(topology["server_cpus"]):
        port = args.port + i
        with socket.socket() as check:
            check.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            check.bind(("127.0.0.1", port))
        command = [
            ROOT / "build/backend/backend_server", "--host", "127.0.0.1", "--port", port,
            "--workers", args.workers, "--allocation", args.allocation, "--burst", args.burst,
            "--antagonist", str(antagonist).lower(),
            "--antagonist-start-file", directory / "antagonist-start-us.json",
            "--antagonist-on-ms", int(args.antagonist_on_ms),
            "--antagonist-off-ms", int(args.antagonist_off_ms),
            "--antagonist-multiplier", args.antagonist_multiplier,
            "--antagonist-pattern", args.antagonist_pattern,
            "--history-ms", args.history_ms,
            "--retain-latency", str(args.retain_latency).lower(),
            "--work-conserving", str(args.work_conserving).lower(),
            "--work-multiplier", args.slow_multiplier if i >= args.servers - args.slow_servers else 1,
            "--seed", (args.seed if seed is None else seed) + 1009 * i,
            "--metrics", directory / f"server-{i}.csv",
        ]
        log = directory / f"server-{i}.log"
        if args.servers_per_core > 1:
            child, actual = processes.launch(command, [cpu], log,
                                            cpu_quota=backend_cpu_quota(args))
        else:
            child, actual = processes.launch(command, [cpu], log)
        commands.append(actual)
        ready_by = time.monotonic() + 10
        while True:
            if child.poll() is not None:
                raise RuntimeError(f"server {i} exited: inspect {directory}/server-{i}.log")
            try:
                payload, midpoint = rpc(port, 7, 8)
                _, _, elapsed_us, _, _ = struct.unpack("!QQQII", payload)
                starts.append(midpoint - elapsed_us)
                if args.servers_per_core > 1:
                    unit, _, quota = processes.units[-1]
                    snapshot = processes.quota_snapshot(unit, quota)
                    if not snapshot["affinity"] or any(
                        allowed != [cpu] for allowed in snapshot["affinity"].values()
                    ):
                        raise RuntimeError(f"server {i} did not retain CPU affinity {cpu}")
                    write_manifest(log.with_suffix(".cgroup.json"), snapshot)
                break
            except (OSError, RuntimeError):
                if time.monotonic() >= ready_by:
                    raise RuntimeError(f"server {i} not ready on port {port}")
                time.sleep(.05)
        endpoints.append(f"127.0.0.1:{port}")
    return ",".join(endpoints), starts, commands


def client_exit_grace(args, duration):
    grace = getattr(args, "client_exit_grace_seconds", None)
    if grace is None:
        return max(120., .05 * duration)
    if not math.isfinite(grace) or grace < 0:
        raise ValueError("client-exit-grace-seconds must be finite and nonnegative")
    return grace


def save_client_timeout(directory, clients, budget):
    diagnostic = {**budget, "observed_monotonic_s": time.monotonic(), "clients": []}
    for i, child in enumerate(clients):
        csv_path = directory / f"client-{i}.csv"
        log_path = directory / f"client-{i}.log"
        item = {"client": i, "pid": child.pid, "returncode": child.poll(),
                "csv_bytes": csv_path.stat().st_size if csv_path.exists() else None,
                "csv_tmp_bytes": csv_path.with_suffix(".csv.tmp").stat().st_size
                if csv_path.with_suffix(".csv.tmp").exists() else None}
        if log_path.exists():
            with log_path.open("rb") as stream:
                stream.seek(max(0, log_path.stat().st_size - 8192))
                item["log_tail"] = stream.read().decode(errors="replace")
        for name in ("status", "wchan"):
            path = Path(f"/proc/{child.pid}/{name}")
            try:
                item[name] = path.read_text()
            except OSError as error:
                item[name] = f"unavailable: {error}"
        diagnostic["clients"].append(item)
    path = directory / "client-timeout.json"
    write_manifest(path, diagnostic)
    return path


def execute_clients(args, directory, topology, processes, endpoints, phases, alpha_us, seed):
    duration = phases[-1]["end_s"]
    grace = client_exit_grace(args, duration)
    start_us = time.monotonic_ns() // 1000 + 2_000_000
    write_manifest(directory / "antagonist-start-us.json", start_us)
    schedule = ",".join(f'{p["start_s"]:.6f}:{p["policy"]}' for p in phases)
    clients, commands = [], []
    process_count = args.client_processes or args.clients
    offset = 0
    for i in range(process_count):
        logical = args.clients // process_count + (i < args.clients % process_count)
        ramp = ",".join(
            f'{p["end_s"] - p["start_s"]:.6f}s:{p["qps"] * logical / args.clients:.9f}'
            for p in phases
        )
        command = [
            ROOT / "build/workload-generator/workload_generator",
            "--servers", endpoints, "--policy", phases[0]["policy"], "--ramp", ramp,
            "--policy-phases", schedule, "--start-us", start_us,
            "--cost-mean", args.cost_mean, "--cost-sd", args.cost_sd,
            "--seed", seed + 7919 * offset, "--timeout-ms", args.request_timeout_ms,
            "--logical-clients", logical, "--logical-client-offset", offset,
            "--routing-diagnostics", str(args.routing_diagnostics).lower(),
            "--max-outstanding", 0, "--unhealthy-after", 1_000_000_000,
            "--wrr-weight-mode", "cpu",
            "--wrr-report-ms", args.wrr_report_ms,
            "--control-time-scale", args.control_time_scale,
            "--pool-size", args.pool_size,
            "--q-rif", args.q_rif if args.q_rif is not None else (.75 if args.figure == "7" else .84),
            "--hcl-inclusive", str(args.hcl_inclusive).lower(),
            "--r-probe", args.r_probe, "--r-remove", args.r_remove, "--delta", 1,
            "--probe-max-age-ms", args.probe_max_age_ms,
            "--probe-timeout-ms", args.probe_timeout_ms, "--idle-probe-ms", args.idle_probe_ms,
            "--num-clients", args.clients, "--linear-alpha-us", alpha_us,
            "--linear-lambda", args.linear_lambda,
            "--yarp-poll-ms", args.yarp_poll_ms,
            "--out", directory / f"client-{i}.csv",
        ]
        child, actual = processes.launch(command, topology["client_cpus"], directory / f"client-{i}.log")
        clients.append(child)
        commands.append(actual)
        offset += logical
    monitors = []
    if args.network_monitor_seconds > 0:
        used = set(topology["server_cpus"] + topology["client_cpus"])
        spare = next(core[0] for core in topology["physical_cores"] if not used.intersection(core))
        for index, phase in enumerate(phases):
            if not math.isclose(phase["load"], .7, abs_tol=1e-9):
                continue
            width = args.network_monitor_seconds
            begin = phase["start_s"] + args.warmup_seconds
            span = phase["end_s"] - begin
            window = getattr(args, "network_monitor_window", "middle")
            first = begin + (.25 * span if window == "middle" else 0)
            last = begin + (.75 * span if window == "middle" else span) - width
            if last < first:
                raise ValueError("network capture must fit in the "
                                 f'{"middle half" if window == "middle" else "post-warmup window"} '
                                 "of the 70% measurement")
            offset_s = random.Random(seed + index).uniform(first, last)
            path = directory / f'network-{phase["policy"]}-{index}.plan.json'
            write_manifest(path, {
                "start_monotonic_us": start_us + int(offset_s * 1e6), "seconds": width,
                "max_packets": args.network_monitor_packets, "first_port": args.port,
                "servers": args.servers, "pcap": str(path.with_suffix(".pcap")),
                "policy": phase["policy"], "load": phase["load"], "seed": seed,
                "trial": str(directory), "cpu": spare, "post_warmup": True,
            })
            child, actual = processes.launch(
                ["nice", "-n", "19", sys.executable, ROOT / "experiments/network_monitor.py",
                 "--plan", path], [spare], path.with_suffix(".log")
            )
            monitors.append(child)
            commands.append(actual)
    budget = {
        "scheduled_start_monotonic_s": start_us / 1e6,
        "scheduled_duration_s": duration,
        "request_drain_s": args.request_timeout_ms / 1000,
        "client_exit_grace_s": grace,
    }
    finish_by = start_us / 1e6 + duration + budget["request_drain_s"] + grace
    budget["deadline_monotonic_s"] = finish_by
    write_manifest(directory / "client-execution.json", budget)
    print(f"Client budget: {duration:.1f}s scheduled + "
          f'{budget["request_drain_s"]:.1f}s request drain + {grace:.1f}s exit grace '
          "(wall time; request deadlines unchanged)", flush=True)
    for i, child in enumerate(clients):
        remaining = finish_by - time.monotonic()
        try:
            if remaining <= 0 and child.poll() is None:
                raise subprocess.TimeoutExpired(child.args, 0)
            child.wait(timeout=max(0, remaining))
        except subprocess.TimeoutExpired as error:
            diagnostic = save_client_timeout(directory, clients, budget)
            raise RuntimeError(
                f"client {i} exceeded the process execution budget; diagnostics: {diagnostic}. "
                "Inspect client logs and CSV status before increasing --client-exit-grace-seconds; "
                "this can indicate delayed dispatch, drain, output writing or shutdown."
            ) from error
        if child.returncode != 0:
            raise RuntimeError(f"client {i} failed: inspect {directory}/client-{i}.log")
        path = directory / f"client-{i}.csv"
        if not path.exists():
            raise RuntimeError(f"client {i} did not create its metrics file")
        if path.stat().st_size == 0:
            # The generator always writes a header; a 0-byte file means it never got that far.
            raise RuntimeError(f"client {i} wrote an empty metrics file (no header)")

    # A finite Poisson stream may have zero arrivals (header-only file); the aggregate must not.
    def has_data_rows(path):
        with open(path, newline="") as stream:
            next(stream, None)  # header
            return any(line.strip() for line in stream)

    nonempty_streams = sum(
        1 for i in range(process_count)
        if has_data_rows(directory / f"client-{i}.csv")
    )
    if nonempty_streams == 0:
        raise RuntimeError("all client generators produced empty metrics files")
    for monitor in monitors:
        monitor.wait(timeout=10)
        if monitor.returncode != 0:
            raise RuntimeError(f"network capture failed; inspect {directory}/network-*.log")
    return start_us, commands


def calibrate(args, output, topology):
    directory = output / "calibration"
    directory.mkdir()
    # CostDistribution is N(mean,sd) conditioned on X >= 1, not clipped at zero.
    mean_cost = expected_work_cost(args)
    nominal_qps = args.servers * args.allocation * 1e6 / mean_cost
    phases = [{"start_s": 0, "end_s": args.calibration_seconds, "policy": "round_robin",
               "load": args.calibration_load, "qps": nominal_qps * args.calibration_load}]
    with Processes(client_shutdown_seconds=max(
        300., args.request_timeout_ms / 1000 + client_exit_grace(args, phases[-1]["end_s"])
    )) as processes:
        endpoints, starts, server_commands = start_servers(args, directory, topology, processes, antagonist=False)
        start, client_commands = execute_clients(
            args, directory, topology, processes, endpoints, phases, args.cost_mean, args.seed
        )
    observed, solitary, successful = [], [], []
    for path in directory.glob("client-*.csv"):
        with path.open() as stream:
            for row in csv.DictReader(stream):
                if int(row["status"]) == 0:
                    successful.append(row)
                    observed.append(float(row["cost"]))
                    if int(row["rif_at_admission"]) == 1:
                        solitary.append(float(row["server_latency_us"]))
    if len(solitary) < 20:
        raise RuntimeError(f"only {len(solitary)} successful RIF-1 samples; increase --calibration-seconds")
    alpha_us = statistics.median(solitary)
    if args.linear_alpha_us:
        alpha_us = args.linear_alpha_us
    # CPU work is explicitly measured in CPU microseconds; calibration validates
    # this against actual counters rather than treating wall service time as CPU.
    cpu_delta = completed_delta = 0
    for path in directory.glob("server-*.csv"):
        with path.open() as stream:
            rows = list(csv.DictReader(stream))
        if len(rows) < 2:
            raise RuntimeError(f"insufficient CPU telemetry in {path}")
        cpu_delta += int(rows[-1]["cpu_us"]) - int(rows[0]["cpu_us"])
        completed_delta += int(rows[-1]["completed"]) - int(rows[0]["completed"])
    if completed_delta <= 0 or cpu_delta <= 0:
        raise RuntimeError("calibration observed no real CPU work")
    measured_cost = cpu_delta / completed_delta
    expected_cpu = measured_cost * mean_cost / statistics.mean(observed)
    return {
        "nominal_qps": args.servers * args.allocation * 1e6 / expected_cpu,
        "alpha_us": alpha_us, "rif1_samples": len(solitary),
        "expected_mean_cost_us": mean_cost, "observed_mean_cost_us": statistics.mean(observed),
        "observed_cpu_us_per_completion": measured_cost,
        "calibrated_expected_cpu_us": expected_cpu,
        "start_us": start, "server_starts_us": starts,
        "commands": server_commands + client_commands,
    }


def trial(args, output, topology, phases, alpha_us, repeat, name):
    directory = output / name
    directory.mkdir()
    seed = args.repeat_seeds[repeat] if args.repeat_seeds else args.seed + repeat * 104729
    with Processes(client_shutdown_seconds=max(
        300., args.request_timeout_ms / 1000 + client_exit_grace(args, phases[-1]["end_s"])
    )) as processes:
        endpoints, starts, server_commands = start_servers(args, directory, topology, processes, seed=seed)
        cpu_before = resource.getrusage(resource.RUSAGE_CHILDREN)
        wall_before = time.monotonic()
        start, client_commands = execute_clients(
            args, directory, topology, processes, endpoints, phases, alpha_us, seed
        )
        client_wall = time.monotonic() - wall_before
        cpu_after = resource.getrusage(resource.RUSAGE_CHILDREN)
        client_cpu = cpu_after.ru_utime + cpu_after.ru_stime - cpu_before.ru_utime - cpu_before.ru_stime
    return {
        "path": str(directory), "start_us": start, "antagonist_start_us": start,
        "server_starts_us": starts,
        "repeat": repeat, "seed": seed, "warmup_s": args.warmup_seconds, "phases": phases,
        "client_cpu_seconds": client_cpu, "client_wall_seconds": client_wall,
        "commands": server_commands + client_commands,
    }


def run(args, calibration=None):
    if getattr(args, "check_workload_preflight", False) and not args.auto_fit:
        raise ValueError("--check-workload-preflight requires --auto-fit")
    if getattr(args, "preflight_only", False) and (
        not args.auto_fit or getattr(args, "skip_workload_preflight", False)
    ):
        raise ValueError("--preflight-only requires --auto-fit without --skip-workload-preflight")
    numbers = (
        args.allocation, args.burst, args.cost_mean, args.cost_sd, args.phase_seconds,
        args.warmup_seconds, args.calibration_seconds, args.antagonist_on_ms, args.antagonist_off_ms,
        args.antagonist_multiplier, args.linear_lambda, args.calibration_load,
        args.r_probe, args.r_remove,
        args.yarp_poll_ms,
        args.wrr_report_ms,
        args.probe_timeout_ms, args.idle_probe_ms, args.request_timeout_ms, args.paper_nominal_qps,
    )
    if not all(math.isfinite(value) for value in numbers):
        raise ValueError("experiment numbers must be finite")
    client_exit_grace(args, 0)
    if not math.isfinite(args.network_monitor_seconds) or args.network_monitor_seconds < 0:
        raise ValueError("network-monitor-seconds must be finite and nonnegative")
    if args.network_monitor_packets < 1:
        raise ValueError("network-monitor-packets must be positive")
    if args.paper_nominal_qps <= 0 or args.paper_servers < 1:
        raise ValueError("paper nominal QPS and server count must be positive")
    if args.time_scale != "auto" and (
        not math.isfinite(float(args.time_scale)) or not 0 < float(args.time_scale) <= 86400
    ):
        raise ValueError("time-scale must be auto or a positive finite factor <=86400")
    if not 1 <= args.request_timeout_ms <= 86400000 or not 1 <= args.probe_timeout_ms <= 86400000:
        raise ValueError("request/probe timeouts must be in 1..86400000 ms")
    if not 0 <= args.idle_probe_ms <= 86400000:
        raise ValueError("idle-probe-ms must be in 0..86400000")
    if args.servers < 2 or args.clients < 1:
        raise ValueError("need at least two servers and one client")
    if not 0 <= args.slow_servers <= args.servers or not 1 <= args.slow_multiplier <= 16:
        raise ValueError("slow-servers must be in [0,servers] and slow-multiplier in [1,16]")
    if args.client_processes is not None and not 1 <= args.client_processes <= args.clients:
        raise ValueError("client-processes must be in [1,clients]")
    if not 0 < args.allocation <= args.burst <= backend_cpu_quota(args):
        raise ValueError("require 0 < allocation <= burst <= rounded 1/servers-per-core quota")
    if args.phase_seconds <= args.warmup_seconds or args.warmup_seconds < 0:
        raise ValueError("phase duration must exceed the non-negative warmup")
    if min(args.cost_mean, args.calibration_seconds, args.repeats, args.workers) <= 0 or args.cost_sd < 0:
        raise ValueError("invalid cost, duration, repeats or workers")
    if min(args.antagonist_on_ms, args.antagonist_off_ms) <= 0:
        raise ValueError("antagonist episode means must be positive")
    if args.antagonist_pattern not in ANTAGONIST_PATTERNS:
        raise ValueError("unknown antagonist pattern")
    if args.antagonist_multiplier != 0 and args.antagonist_multiplier < 1:
        raise ValueError("antagonist multiplier must be 0 (floor) or >=1")
    if not 0 <= args.linear_lambda <= 1 or (
        args.q_rif is not None and not 0 <= args.q_rif <= 1
    ):
        raise ValueError("Linear lambda and Q_RIF must be in [0,1]")
    if not 0 < args.calibration_load <= 1 or not 1 <= args.history_ms <= 86_400_000:
        raise ValueError("calibration load must be in (0,1] and history-ms in 1..86400000")
    if args.repeat_seeds is not None and (
        args.figure not in ("6", "7") or len(args.repeat_seeds) != args.repeats
        or any(not isinstance(seed, int) or seed < 0 for seed in args.repeat_seeds)
    ):
        raise ValueError("repeat-seeds needs one nonnegative integer per Figure 6/7 repeat")
    if not 0 < args.r_probe <= args.servers or args.r_remove < 0:
        raise ValueError("probe rate must be in (0,servers] and removal rate nonnegative")
    if not 1 <= args.probe_max_age_ms <= 86_400_000:
        raise ValueError("probe-max-age-ms must be in 1..86400000")
    if not 0 <= args.yarp_poll_ms <= 86_400_000:
        raise ValueError("yarp-poll-ms must be in [0,86400000]")
    if not 0 <= args.wrr_report_ms <= 86_400_000:
        raise ValueError("wrr-report-ms must be in [0,86400000]")
    if not args.loads or any(not math.isfinite(x) or x <= 0 for x in args.loads):
        raise ValueError("loads must be finite and positive")
    if args.figure == "6" and args.loads != sorted(args.loads):
        raise ValueError("Figure 6 ramp loads must be increasing")
    if len(set(args.loads)) != len(args.loads) or not args.policies or (
        len(set(args.policies)) != len(args.policies) or
        set(args.policies) - set(POLICIES + sorted(LL_POLICIES) +
                                 [f"ll_po{d}c" for d in range(1, 11)] +
                                 [f"yarp_po{d}c" for d in (1, 3, 5, 10)])
    ):
        raise ValueError("loads/policies must be unique and policies must be known")
    if args.figure == "7" and not args.no_plot and (
        set(args.policies) - LL_POLICIES != set(POLICIES) - LL_POLICIES
        or len(set(args.policies) & LL_POLICIES) != 1 or set(args.loads) != {.7, .9}
    ):
        raise ValueError("partial Figure 7 sweeps require --no-plot")
    if args.port < 1024 or args.port + args.servers > 65536:
        raise ValueError("invalid unprivileged backend port range")
    if args.figure == "smoke" and args.repeats != 1:
        raise ValueError("smoke requires one repeat")
    if not 2 <= args.pool_size < args.servers or (
        (1 - args.pool_size / args.servers) * args.r_probe - args.r_remove <= 0
    ):
        raise ValueError("scaled pool must be >=2, smaller than fleet, with a positive reuse denominator")
    topology = experiment_placement(args)
    if topology.get("shared_core_fallback"):
        print("Warning: CI shared-core fallback shares backend/client CPUs without per-backend "
              "quotas; this is a functional test, not a performance reproduction.",
              file=sys.stderr, flush=True)
    if args.network_monitor_seconds > 0:
        if not any(math.isclose(load, .7, abs_tol=1e-9) for load in args.loads):
            raise ValueError("network monitoring requires a 70% load phase")
        used = set(topology["server_cpus"] + topology["client_cpus"])
        if not any(not used.intersection(core) for core in topology["physical_cores"]):
            raise ValueError("network monitoring requires a spare physical core")
        subprocess.run([sys.executable, ROOT / "experiments/network_monitor.py", "--check"], check=True)
    check_cpu_quota(args)
    print("Warning: CPU affinity and quotas do not provide exclusive cores; unrelated "
          "Linux processes and host activity may contend for these CPUs.", file=sys.stderr, flush=True)
    print(f"Layout: {args.servers} servers, {args.clients} clients, "
          f"{args.workers} workers/backend, pool={args.pool_size}, "
          f"probes/query={args.r_probe:g}, removals/query={args.r_remove:g}, "
          f"servers/core={args.servers_per_core}, client cores={args.client_cores}", flush=True)
    output = Path(args.out).resolve()
    output.mkdir(parents=True, exist_ok=False)
    manifest_path = output / "manifest.json"
    manifest = {
        "figure": args.figure,
        "source_commit": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip(),
        "source_dirty": subprocess.run(["git", "diff", "--quiet"], cwd=ROOT).returncode != 0,
        "settings": {key: str(value) if isinstance(value, Path) else value for key, value in vars(args).items()},
        "topology": topology,
        "deadline_us": args.request_timeout_ms * 1000, "trials": [], "status": "calibrating",
        "measurement": "actual work-thread CPU; antagonist limits CPU availability but burns no CPU",
        "antagonist_clock": "shared scheduled client start; monotonic microseconds",
        "comparison": ("CI shared-core fallback, not a performance reproduction"
                       if topology.get("shared_core_fallback") else
                       "shared-core cgroup experiment, not independent machine isolation"
                       if args.servers_per_core > 1 else
                       "scaled single-host experiment, not the paper's 100 independent machines"),
        "stationary_capacity_in_allocations": expected_capacity(args) / args.allocation,
        "antagonist_on_capacity": constrained_capacity(args),
        "antagonist_off_capacity": args.burst,
        "backend_cpu_quota": backend_cpu_quota(args) if args.servers_per_core > 1 else None,
        "cpu_quota_scope": ("whole backend process, including probes; per 100ms period"
                            if args.servers_per_core > 1 else None),
        "network_monitoring": {
            "enabled": args.network_monitor_seconds > 0, "load": .7,
            "seconds": args.network_monitor_seconds, "max_packets": args.network_monitor_packets,
            "decode": "offline after all measurements", "performance_overhead": "nonzero; diagnostic run",
        },
    }
    write_manifest(manifest_path, manifest)
    try:
        requested = copy.deepcopy(args)
        manifest["reference_settings"] = dict(manifest["settings"])
        if args.auto_fit:
            check_requested = (getattr(args, "check_workload_preflight", False)
                               or getattr(args, "preflight_only", False))
            if getattr(args, "skip_workload_preflight", False) or not check_requested:
                manifest["packing_preflight"] = {
                    "status": "skipped",
                    "validation": ("unvalidated experimental override"
                                   if getattr(args, "skip_workload_preflight", False)
                                   else "not screened (opt-in check disabled)"),
                    "reason": ("explicit override" if getattr(args, "skip_workload_preflight", False)
                               else "opt-in check not requested"),
                }
                print("Packing preflight not run; workload consistency is unvalidated "
                      "(use --check-workload-preflight to enable the optional screen).",
                      file=sys.stderr, flush=True)
            else:
                from experiments import packing_preflight
                manifest["status"] = "preflighting"
                write_manifest(manifest_path, manifest)
                manifest["packing_preflight"] = packing_preflight.run(
                    requested, output / "packing-preflight"
                )
                if getattr(args, "preflight_only", False):
                    manifest["status"] = "preflight_complete"
                    write_manifest(manifest_path, manifest)
                    return manifest
        if calibration is None:
            cost = expected_work_cost(args) * (
                1 + args.slow_servers / args.servers * (args.slow_multiplier - 1))
            estimated_qps = args.servers * args.allocation * 1e6 / cost
            bootstrap, bootstrap_scale = scaled_timings(requested, estimated_qps)
            calibration = calibrate(bootstrap, output, topology)
            calibration["bootstrap_timing"] = bootstrap_scale
        args, timing = scaled_timings(requested, calibration["nominal_qps"])
        if args.network_monitor_seconds > 0 and (
            (args.phase_seconds - args.warmup_seconds) /
            (2 if getattr(args, "network_monitor_window", "middle") == "middle" else 1)
            < args.network_monitor_seconds
        ):
            raise ValueError("network capture window exceeds the selected post-warmup measurement window")
        manifest["timing"] = timing
        manifest["settings"] = {key: str(value) if isinstance(value, Path) else value
                                for key, value in vars(args).items()}
        manifest["deadline_us"] = args.request_timeout_ms * 1000
        manifest["reporting"] = {
            "wrr": "estimated Prequal budget" if args.wrr_report_ms == 0 else "fixed interval",
            "yarp": "estimated Prequal budget" if args.yarp_poll_ms == 0 else "fixed interval",
            "target": "offered queries * r_probe + Poisson idle-probing allowance",
            "limitation": "matched expected sent-report rates, not forced equal successful responses",
        }
        manifest["calibration"] = calibration
        manifest["status"] = "running"
        write_manifest(manifest_path, manifest)
        print(f'Nominal capacity {calibration["nominal_qps"]:.2f} qps; '
              f'Linear alpha {calibration["alpha_us"]:.1f} us '
              f'({calibration["rif1_samples"]} RIF-1 observations)', flush=True)
        print(f'Time scale {timing["factor"]:.4g}x; phase {args.phase_seconds:.1f}s; '
              f'probe expiry {args.probe_max_age_ms}ms; deadline {args.request_timeout_ms}ms. '
              'Budget-matched poll intervals derive from QPS, not another multiplication.',
              flush=True)
        if args.figure in ("6", "smoke"):
            phases = []
            for load in args.loads:
                for policy in ("wrr", "prequal"):
                    start = len(phases) * args.phase_seconds
                    phases.append({
                        "start_s": start, "end_s": start + args.phase_seconds,
                        "policy": policy, "load": load, "qps": load * calibration["nominal_qps"],
                    })
            for repeat in range(args.repeats):
                name = "ramp" if args.repeats == 1 else f"ramp-r{repeat}"
                manifest["trials"].append(trial(
                    args, output, topology, phases, calibration["alpha_us"], repeat, name,
                ))
                write_manifest(manifest_path, manifest)
        else:
            jobs = [(repeat, load, policy) for repeat in range(args.repeats)
                    for load in args.loads for policy in args.policies]
            random.Random(args.seed).shuffle(jobs)
            for repeat, load, policy in jobs:
                print(f"Figure 7: repeat={repeat} load={load:.0%} policy={policy}", flush=True)
                phases = [{
                    "start_s": 0, "end_s": args.phase_seconds,
                    "policy": policy, "load": load, "qps": load * calibration["nominal_qps"],
                }]
                manifest["trials"].append(trial(
                    args, output, topology, phases, calibration["alpha_us"], repeat,
                    f"{policy}-{load * 100:g}-r{repeat}",
                ))
                write_manifest(manifest_path, manifest)
        if args.figure != "smoke":
            spec = importlib.util.spec_from_file_location("analysis", ROOT / "metrics/analysis.py")
            analysis = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(analysis)
            summary = analysis.analyze(manifest_path, plots=not args.no_plot)
            if args.figure == "6":
                comparisons = []
                for measured in manifest["trials"]:
                    for load in args.loads:
                        rows = {r["policy"]: r for r in summary
                                if r["load"] == load and r["repeat"] == measured["repeat"]}
                        comparisons.append({
                            "load": load, "repeat": measured["repeat"], "seed": measured["seed"],
                            "wrr_errors_per_s": rows["wrr"]["errors_per_s"],
                            "prequal_errors_per_s": rows["prequal"]["errors_per_s"],
                            "wrr_p99_us": rows["wrr"]["p99_us"],
                            "prequal_p99_us": rows["prequal"]["p99_us"],
                            "prequal_lower_p99": rows["prequal"]["p99_us"] < rows["wrr"]["p99_us"],
                        })
                (output / "comparison.json").write_text(json.dumps(comparisons, indent=2) + "\n")
        manifest["status"] = "complete"
        write_manifest(manifest_path, manifest)
    except BaseException as error:
        manifest["status"] = "failed"
        manifest["error"] = str(error)
        write_manifest(manifest_path, manifest)
        raise
    print(f"Saved {manifest_path}", flush=True)
    return manifest


def options(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--figure", choices=("smoke", "6", "7"), default="smoke")
    parser.add_argument("--servers", type=automatic_count,
                        help="backend count or auto (default: available physical cores minus one)")
    parser.add_argument("--servers-per-core", type=int, default=1,
                        help="backends pinned to each core; >1 enforces whole-process cgroup quotas")
    parser.add_argument("--auto-fit", action="store_true",
                        help="fit requested servers after reserving client cores and one other core")
    parser.add_argument("--preflight-only", action="store_true",
                        help="run matched packing pilots without starting the full measurement")
    preflight = parser.add_mutually_exclusive_group()
    preflight.add_argument("--check-workload-preflight", action="store_true",
                           help="enable the optional matched packing screen before measurement")
    preflight.add_argument("--skip-workload-preflight", action="store_true",
                           help="explicitly skip the optional packing screen (already off by default)")
    parser.add_argument("--keep-raw", action="store_true",
                        help="retain request/server CSVs after CLI analysis (default: summaries only)")
    parser.add_argument("--allow-shared-cores", action="store_true",
                        help="CI-only unisolated backend/client CPU sharing; not a performance reproduction")
    parser.add_argument("--server-cores", type=int,
                        help="backend physical-core budget for --auto-fit (default: all remaining)")
    parser.add_argument("--clients-per-cpu", type=int, default=50,
                        help="target clients per logical CPU, within reserved client cores (default: 50)")
    parser.add_argument("--client-cores", type=int,
                        help="physical cores reserved for clients (default: 1)")
    parser.add_argument("--clients", type=automatic_count,
                        help="logical client count or auto (default: servers)")
    parser.add_argument("--client-processes", type=int,
                        help="host independent logical clients in this many processes (default: clients)")
    parser.add_argument("--routing-diagnostics", action="store_true")
    parser.add_argument("--network-monitor-seconds", type=float, default=0,
                        help="bounded payload-only captures at 70%%, after warmup, on a spare core")
    parser.add_argument("--network-monitor-packets", type=int, default=100000)
    parser.add_argument("--network-monitor-window", choices=("middle", "post-warmup"), default="middle",
                        help="capture placement; middle preserves the normal diagnostic window")
    parser.add_argument("--workers", type=automatic_count,
                        help="workers per backend or auto (default: 10, independent of packing)")
    parser.add_argument("--slow-servers", type=int, default=0)
    parser.add_argument("--slow-multiplier", type=int, default=2)
    parser.add_argument("--retain-latency", action="store_true")
    parser.add_argument("--work-conserving", action="store_true")
    parser.add_argument("--allocation", type=automatic_capacity,
                        help="nominal backend CPU or auto (default: .25/servers-per-core)")
    parser.add_argument("--burst", type=automatic_capacity,
                        help="peak backend CPU or auto (default: 1/servers-per-core)")
    parser.add_argument("--cost-mean", type=float, default=2562.5)
    parser.add_argument("--cost-sd", type=float, default=2562.5)
    parser.add_argument("--antagonist-on-ms", type=int, default=26_400)
    parser.add_argument("--antagonist-off-ms", type=int, default=5600)
    parser.add_argument("--antagonist-multiplier", type=float, default=0,
                        help="0 protects allocation; >=1 uses burst/multiplier during ON episodes")
    parser.add_argument("--antagonist-pattern", choices=ANTAGONIST_PATTERNS, default="exponential")
    parser.add_argument("--history-ms", type=int, default=100)
    parser.add_argument("--phase-seconds", type=float, default=30)
    parser.add_argument("--warmup-seconds", type=float, default=5)
    parser.add_argument("--calibration-seconds", type=float, default=20)
    parser.add_argument("--calibration-load", type=float, default=.1)
    parser.add_argument("--time-scale",
                        help="auto uses calibrated per-server throughput versus the paper anchor; "
                             "numeric factor overrides (Figure 6/7 default auto; smoke 1)")
    parser.add_argument("--paper-nominal-qps", type=float, default=5600 / .75,
                        help="reference fleet QPS at 100%% allocation (default Figure 6 estimate 7466.67)")
    parser.add_argument("--paper-servers", type=int, default=100)
    parser.add_argument("--request-timeout-ms", type=int, default=5000)
    parser.add_argument("--client-exit-grace-seconds", type=float,
                        help="extra wall seconds for client exit beyond schedule/request drain; "
                             "default max(120s, 5%% of scheduled duration); never reference-scaled")
    parser.add_argument("--probe-timeout-ms", type=int, default=200)
    parser.add_argument("--idle-probe-ms", type=int, default=100)
    parser.add_argument("--pool-size", type=automatic_count,
                        help="pool entries or auto (default: max(4,floor(.16*servers)), validity-capped)")
    parser.add_argument("--pool-fraction", type=float, default=.16,
                        help="automatic pool fraction, with a small-fleet target floor of four (default: .16)")
    parser.add_argument("--r-probe", type=float,
                        help="probes per query (default: min(3,servers))")
    parser.add_argument("--r-remove", type=float,
                        help="removals per query (default: min(1, half the pool-of-two probe gain))")
    parser.add_argument("--probe-max-age-ms", type=int, default=1000)
    parser.add_argument("--yarp-poll-ms", type=float, default=0,
                        help="0 matches Prequal's estimated probe budget; 500 retains paper interval")
    parser.add_argument("--wrr-report-ms", type=float, default=0,
                        help="0 matches Prequal's estimated report budget (scaled experiment); "
                             "positive value fixes the out-of-band interval")
    parser.add_argument("--q-rif", type=float, default=None)
    parser.add_argument("--hcl-inclusive", action="store_true")
    parser.add_argument("--linear-lambda", type=float, default=.5)
    parser.add_argument("--linear-alpha-us", type=float, default=0,
                        help="fixed Linear alpha in microseconds; 0 uses the calibrated value")
    parser.add_argument("--repeats", type=int, help="independent trials (Figure 6 default 3; otherwise 1)")
    parser.add_argument("--repeat-seeds", type=int, nargs="+")
    parser.add_argument("--label", default="", help="additional Figure 7 chart label")
    parser.add_argument("--loads", type=float, nargs="+",
                        help="offered load / nominal allocation; Figure 6 shared-core default "
                             "25,35,50,65,80,100,120,140,160%%; dedicated: paper ramp; Figure 7: 70,90%%")
    parser.add_argument("--policies", choices=list(dict.fromkeys(POLICIES + sorted(LL_POLICIES))) +
                        [f"ll_po{d}c" for d in range(1, 11) if d != 2] +
                        [f"yarp_po{d}c" for d in (1, 3, 5, 10)],
                        nargs="+", default=POLICIES)
    parser.add_argument("--no-plot", action="store_true", help="write summaries only for partial sweeps")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--port", type=int, default=19000)
    parser.add_argument("--out", required=True)
    initial, _ = parser.parse_known_args(argv)
    if initial.config:
        with initial.config.open() as stream:
            config = yaml.safe_load(stream)
        known = {action.dest for action in parser._actions}
        if not isinstance(config, dict) or set(config) - known:
            raise ValueError("config must be a mapping of known option names")
        parser.set_defaults(**config)
    return resolve_layout(parser.parse_args(argv))


if __name__ == "__main__":
    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        args = options()
        run(args)
        if not args.keep_raw and not args.preflight_only:
            from experiments.retain_results import compact
            compact(Path(args.out) / "manifest.json", apply=True)
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as error:
        print(f"experiment failed: {error}", file=sys.stderr)
        sys.exit(1)