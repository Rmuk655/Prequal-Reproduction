"""Bounded localhost RPC capture; decoding is deliberately a separate offline step."""

import argparse
import json
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import tempfile
import time


def executable():
    private = Path(f"/usr/local/lib/prequal-capture-{os.getuid()}/tcpdump")
    tool = str(private) if private.is_file() else shutil.which("tcpdump")
    if not tool:
        raise RuntimeError("tcpdump missing; run bash experiments/setup_network_monitor.sh")
    return tool


def interface():
    route = json.loads(subprocess.check_output(
        ["ip", "-j", "route", "get", "127.0.0.1"], text=True
    ))
    return route[0]["dev"]


def wait_until_listening(child, timeout=10):
    deadline = time.monotonic() + timeout
    output = bytearray()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(f"tcpdump did not become ready within {timeout}s: "
                               f"{output.decode(errors='replace').strip()}")
        readable, _, _ = select.select([child.stderr], [], [], remaining)
        if not readable:
            continue
        chunk = os.read(child.stderr.fileno(), 4096)
        if not chunk:
            child.wait(timeout=5)
            raise RuntimeError(f"tcpdump exited before capture readiness ({child.returncode}): "
                               f"{output.decode(errors='replace').strip()}; "
                               "run bash experiments/setup_network_monitor.sh")
        output.extend(chunk)
        if b"listening on " in output:
            return output.decode(errors="replace")


def capture(path, seconds, packets, first_port, servers, device, check=False):
    bpf = "tcp port 0" if check else (
        f"ip and host 127.0.0.1 and tcp portrange {first_port}-{first_port + servers - 1} "
        "and (ip[2:2] - ((ip[0] & 15) << 2) - ((tcp[12] & 240) >> 2) > 0)"
    )
    command = [executable(), "-p", "-i", device, "-nn", "-s", "0", "-B", "4096",
               "-c", str(packets), "-w", str(path), bpf]
    before = time.monotonic_ns() // 1000
    began = time.time()
    after = time.monotonic_ns() // 1000
    child = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                             env={**os.environ, "LC_ALL": "C"})
    try:
        startup_log = wait_until_listening(child)
        try:
            _, errors = child.communicate(timeout=seconds)
        except subprocess.TimeoutExpired:
            child.send_signal(signal.SIGINT)
            _, errors = child.communicate(timeout=5)
        errors = startup_log + errors
        if child.returncode != 0:
            raise RuntimeError(f"capture failed ({child.returncode}): {errors.strip()}; "
                               "run bash experiments/setup_network_monitor.sh")
    finally:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        child.stderr.close()
    end_before = time.monotonic_ns() // 1000
    ended = time.time()
    end_after = time.monotonic_ns() // 1000
    return {"start_epoch": began, "end_epoch": ended, "command": command,
            "clock_anchor_epoch": began,
            "clock_anchor_monotonic_us": (before + after) / 2,
            "clock_anchor_bracket_us": after - before,
            "end_clock_anchor_epoch": ended,
            "end_clock_anchor_monotonic_us": (end_before + end_after) / 2,
            "capture_log": errors, "payload_packets_only": True,
            "limitation": "Sampled diagnostic traffic, not zero-overhead performance evidence"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--plan", type=Path)
    args = parser.parse_args()
    device = interface()
    if args.check:
        if not shutil.which("tshark"):
            raise RuntimeError("TShark missing; run bash experiments/setup_network_monitor.sh")
        with tempfile.TemporaryDirectory(prefix="prequal-capture-check-") as directory:
            capture(Path(directory) / "check.pcap", .2, 1, 19000, 1, device, check=True)
        print(json.dumps({"interface": device, "tcpdump": executable()}))
        return
    if args.plan is None:
        parser.error("--plan is required")
    plan = json.loads(args.plan.read_text())
    delay = plan["start_monotonic_us"] / 1e6 - time.monotonic()
    if delay < -.5:
        raise RuntimeError("missed planned capture window")
    time.sleep(max(0, delay))
    result = capture(Path(plan["pcap"]), plan["seconds"], plan["max_packets"],
                     plan["first_port"], plan["servers"], device)
    result.update(plan)
    result["interface"] = device
    args.plan.with_suffix(".capture.json").write_text(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    main()
