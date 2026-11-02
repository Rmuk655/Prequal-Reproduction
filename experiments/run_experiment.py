"""Run real client/server processes and preserve raw data for Figures 6 and 7."""

import argparse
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


ROOT = Path(__file__).resolve().parents[1]
RAMP_LOADS = [.75, .83, .93, 1.03, 1.14, 1.27, 1.41, 1.57, 1.74]
SHARED_RAMP_LOADS = [.25, .35, .5, .65, .8, 1, 1.2, 1.4, 1.6]
POLICIES = [
    "random", "round_robin", "wrr", "least_loaded", "ll_po2c",
    "yarp_po2c", "linear", "c3", "prequal",
]
ANTAGONIST_PATTERNS = ("exponential", "periodic", "taper", "ramp", "poisson")


def constrained_capacity(args):
    return args.burst / args.antagonist_multiplier if args.antagonist_multiplier else args.allocation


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
    if args.servers_per_core < 1 or (args.client_cores is not None and args.client_cores < 1):
        raise ValueError("servers-per-core and client-cores must be positive")
    if args.clients_per_cpu < 1:
        raise ValueError("clients-per-cpu must be positive")
    if args.server_cores is not None and (not args.auto_fit or args.server_cores < 1):
        raise ValueError("server-cores must be positive and requires --auto-fit")
    if args.auto_fit and args.servers_per_core != 1:
        raise ValueError("--auto-fit calculates packing; do not also set --servers-per-core")
    if args.servers is None:
        args.servers = (len(physical_cores()) - (args.client_cores or 1)) * args.servers_per_core
    if args.servers < 3:
        raise ValueError("need at least three servers and one separate physical core for clients")
    if args.clients is None:
        args.clients = args.servers
    args.client_logical_cpus = None
    if args.auto_fit:
        cores = physical_cores()
        args.client_logical_cpus = max(1, math.ceil(args.clients / args.clients_per_cpu))
        if args.client_cores is None:
            count = 0
            args.client_cores = 0
            for core in reversed(cores):
                count += len(core[:2])
                args.client_cores += 1
                if count >= args.client_logical_cpus:
                    break
        reserved = cores[-args.client_cores:]
        if sum(len(core[:2]) for core in reserved) < args.client_logical_cpus:
            raise ValueError(f"{args.clients} clients need {args.client_logical_cpus} logical CPUs "
                             f"at {args.clients_per_cpu} clients/CPU; increase --client-cores")
        available = len(cores) - args.client_cores
        if available < 1 or (args.server_cores is not None and args.server_cores > available):
            raise ValueError(f"only {max(0, available)} backend physical cores remain after "
                             "reserving client cores; reduce clients or the backend core budget")
        if args.server_cores is None:
            args.server_cores = available
        args.servers_per_core = math.ceil(args.servers / args.server_cores)
    elif args.client_cores is None:
        args.client_cores = 1
    if args.workers is None:
        args.workers = 1 if args.servers_per_core > 1 else args.servers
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
    def __init__(self):
        self.children = []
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

    def close(self):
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
        # Only children launched by this experiment are ever signalled.
        for child in self.children:
            if child.poll() is None:
                child.terminate()
        deadline = time.monotonic() + 10
        for child in self.children:
            try:
                child.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)
        for stream in self.logs:
            stream.close()
        if error is not None:
            raise RuntimeError(f"CPU quota accounting/cleanup failed: {error}") from error

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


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


def execute_clients(args, directory, topology, processes, endpoints, phases, alpha_us, seed):
    start_us = time.monotonic_ns() // 1000 + 2_000_000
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
            "--seed", seed + 7919 * offset, "--timeout-ms", 5000,
            "--logical-clients", logical, "--logical-client-offset", offset,
            "--routing-diagnostics", str(args.routing_diagnostics).lower(),
            "--max-outstanding", 0, "--unhealthy-after", 1_000_000_000,
            "--wrr-weight-mode", "cpu",
            "--pool-size", args.pool_size,
            "--q-rif", args.q_rif if args.q_rif is not None else (.75 if args.figure == "7" else .84),
            "--hcl-inclusive", str(args.hcl_inclusive).lower(),
            "--r-probe", args.r_probe, "--r-remove", args.r_remove, "--delta", 1,
            "--probe-max-age-ms", args.probe_max_age_ms,
            "--probe-timeout-ms", 200, "--idle-probe-ms", 100,
            "--num-clients", args.clients, "--linear-alpha-us", alpha_us,
            "--linear-lambda", args.linear_lambda,
            "--yarp-poll-ms", args.yarp_poll_ms,
            "--out", directory / f"client-{i}.csv",
        ]
        child, actual = processes.launch(command, topology["client_cpus"], directory / f"client-{i}.log")
        clients.append(child)
        commands.append(actual)
        offset += logical
    finish_by = time.monotonic() + phases[-1]["end_s"] + 30
    for i, child in enumerate(clients):
        remaining = finish_by - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("client experiment exceeded its bounded execution time")
        child.wait(timeout=remaining)
        if child.returncode != 0:
            raise RuntimeError(f"client {i} failed: inspect {directory}/client-{i}.log")
        path = directory / f"client-{i}.csv"
        if not path.exists() or path.stat().st_size == 0:
            raise RuntimeError(f"client {i} produced no records")
    return start_us, commands


def calibrate(args, output, topology):
    directory = output / "calibration"
    directory.mkdir()
    # CostDistribution is N(mean,sd) conditioned on X >= 1, not clipped at zero.
    if args.cost_sd:
        a = (1 - args.cost_mean) / args.cost_sd
        probability = .5 * math.erfc(a / math.sqrt(2))
        mean_cost = args.cost_mean + args.cost_sd * math.exp(-a * a / 2) / math.sqrt(2 * math.pi) / probability
    else:
        mean_cost = args.cost_mean
    nominal_qps = args.servers * args.allocation * 1e6 / mean_cost
    phases = [{"start_s": 0, "end_s": args.calibration_seconds, "policy": "round_robin",
               "load": args.calibration_load, "qps": nominal_qps * args.calibration_load}]
    with Processes() as processes:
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
    with Processes() as processes:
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
        "path": str(directory), "start_us": start, "server_starts_us": starts,
        "repeat": repeat, "seed": seed, "warmup_s": args.warmup_seconds, "phases": phases,
        "client_cpu_seconds": client_cpu, "client_wall_seconds": client_wall,
        "commands": server_commands + client_commands,
    }


def run(args, calibration=None):
    numbers = (
        args.allocation, args.burst, args.cost_mean, args.cost_sd, args.phase_seconds,
        args.warmup_seconds, args.calibration_seconds, args.antagonist_on_ms, args.antagonist_off_ms,
        args.antagonist_multiplier, args.linear_lambda, args.calibration_load,
        args.r_probe, args.r_remove,
        args.yarp_poll_ms,
    )
    if not all(math.isfinite(value) for value in numbers):
        raise ValueError("experiment numbers must be finite")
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
        args.figure != "7" or len(args.repeat_seeds) != args.repeats
        or any(not isinstance(seed, int) or seed < 0 for seed in args.repeat_seeds)
    ):
        raise ValueError("repeat-seeds needs one nonnegative integer per Figure 7 repeat")
    if not 0 < args.r_probe <= args.servers or args.r_remove < 0:
        raise ValueError("probe rate must be in (0,servers] and removal rate nonnegative")
    if not 1 <= args.probe_max_age_ms <= 86_400_000:
        raise ValueError("probe-max-age-ms must be in 1..86400000")
    if not 0 <= args.yarp_poll_ms <= 86_400_000:
        raise ValueError("yarp-poll-ms must be in [0,86400000]")
    if not args.loads or any(not math.isfinite(x) or x <= 0 for x in args.loads):
        raise ValueError("loads must be finite and positive")
    if args.figure == "6" and args.loads != sorted(args.loads):
        raise ValueError("Figure 6 ramp loads must be increasing")
    if len(set(args.loads)) != len(args.loads) or not args.policies or (
        len(set(args.policies)) != len(args.policies) or
        set(args.policies) - set(POLICIES + ["least_loaded_cyclic", "least_loaded_random"] +
                                 [f"ll_po{d}c" for d in range(1, 11)] +
                                 [f"yarp_po{d}c" for d in (1, 3, 5, 10)])
    ):
        raise ValueError("loads/policies must be unique and policies must be known")
    if args.figure == "7" and not args.no_plot and (
        set(args.policies) != set(POLICIES) or set(args.loads) != {.7, .9}
    ):
        raise ValueError("partial Figure 7 sweeps require --no-plot")
    if args.port < 1024 or args.port + args.servers > 65536:
        raise ValueError("invalid unprivileged backend port range")
    if args.figure != "7" and args.repeats != 1:
        raise ValueError("repeats are supported for independent Figure 7 trials; repeat a full ramp separately")
    if not 2 <= args.pool_size < args.servers or (
        (1 - args.pool_size / args.servers) * args.r_probe - args.r_remove <= 0
    ):
        raise ValueError("scaled pool must be >=2, smaller than fleet, with a positive reuse denominator")
    topology = experiment_placement(args)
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
        "deadline_us": 5_000_000, "trials": [], "status": "calibrating",
        "measurement": "actual work-thread CPU; antagonist limits CPU availability but burns no CPU",
        "comparison": ("shared-core cgroup experiment, not independent machine isolation"
                       if args.servers_per_core > 1 else
                       "scaled single-host experiment, not the paper's 100 independent machines"),
        "stationary_capacity_in_allocations": expected_capacity(args) / args.allocation,
        "antagonist_on_capacity": constrained_capacity(args),
        "antagonist_off_capacity": args.burst,
        "backend_cpu_quota": backend_cpu_quota(args) if args.servers_per_core > 1 else None,
        "cpu_quota_scope": ("whole backend process, including probes; per 100ms period"
                            if args.servers_per_core > 1 else None),
    }
    write_manifest(manifest_path, manifest)
    try:
        if calibration is None:
            calibration = calibrate(args, output, topology)
        manifest["calibration"] = calibration
        manifest["status"] = "running"
        write_manifest(manifest_path, manifest)
        print(f'Nominal capacity {calibration["nominal_qps"]:.2f} qps; '
              f'Linear alpha {calibration["alpha_us"]:.1f} us '
              f'({calibration["rif1_samples"]} RIF-1 observations)', flush=True)
        if args.figure in ("6", "smoke"):
            phases = []
            for load in args.loads:
                for policy in ("wrr", "prequal"):
                    start = len(phases) * args.phase_seconds
                    phases.append({
                        "start_s": start, "end_s": start + args.phase_seconds,
                        "policy": policy, "load": load, "qps": load * calibration["nominal_qps"],
                    })
            manifest["trials"].append(trial(
                args, output, topology, phases, calibration["alpha_us"], 0, "ramp",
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
                for load in args.loads:
                    rows = {r["policy"]: r for r in summary if r["load"] == load}
                    comparisons.append({
                        "load": load, "wrr_errors_per_s": rows["wrr"]["errors_per_s"],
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
                        help="fit requested servers into available cores after sizing client CPUs")
    parser.add_argument("--server-cores", type=int,
                        help="backend physical-core budget for --auto-fit (default: all remaining)")
    parser.add_argument("--clients-per-cpu", type=int, default=50,
                        help="logical clients per reserved logical CPU in --auto-fit (default: 50)")
    parser.add_argument("--client-cores", type=int,
                        help="physical cores reserved for clients (default: auto-fit demand, else 1)")
    parser.add_argument("--clients", type=automatic_count,
                        help="logical client count or auto (default: servers)")
    parser.add_argument("--client-processes", type=int,
                        help="host independent logical clients in this many processes (default: clients)")
    parser.add_argument("--routing-diagnostics", action="store_true")
    parser.add_argument("--workers", type=automatic_count,
                        help="workers per backend or auto (default: servers; share one core)")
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
    parser.add_argument("--q-rif", type=float, default=None)
    parser.add_argument("--hcl-inclusive", action="store_true")
    parser.add_argument("--linear-lambda", type=float, default=.5)
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--repeat-seeds", type=int, nargs="+")
    parser.add_argument("--label", default="", help="additional Figure 7 chart label")
    parser.add_argument("--loads", type=float, nargs="+",
                        help="offered load / nominal allocation; Figure 6 shared-core default "
                             "25,35,50,65,80,100,120,140,160%%; dedicated: paper ramp; Figure 7: 70,90%%")
    parser.add_argument("--policies", choices=POLICIES + ["least_loaded_cyclic", "least_loaded_random"] +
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
        run(options())
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as error:
        print(f"experiment failed: {error}", file=sys.stderr)
        sys.exit(1)