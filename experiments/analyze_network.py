"""Offline RPC/pool diagnostics. Run only after all experiment measurements finish."""

import argparse
from collections import Counter, defaultdict
import csv
import json
from pathlib import Path
import re
import subprocess

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
NAMES = {1: "QUERY", 2: "QUERY_RESP", 3: "PROBE", 4: "PROBE_RESP",
         5: "HEALTH", 6: "HEALTH_RESP", 7: "TELEMETRY", 8: "TELEMETRY_RESP"}


def decode_capture(metadata, output):
    fields = ["frame.time_epoch", "tcp.stream", "prequal.type", "prequal.request_id",
              "prequal.backend", "prequal.bad_frame"]
    command = ["tshark", "-n", "-r", metadata["pcap"], "-X",
               f"lua_script:{ROOT / 'metrics/prequal_rpc.lua'}",
               "-o", f'prequal.first_port:{metadata["first_port"]}',
               "-o", f'prequal.server_count:{metadata["servers"]}',
               "-Y", "prequal", "-T", "fields", "-E", "header=y"]
    for field in fields:
        command.extend(["-e", field])
    counts, bins, seen = Counter(), Counter(), set()
    first = last = None
    bad = duplicates = 0
    with output.with_suffix(".tshark.log").open("w") as errors:
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=errors, text=True) as child:
            try:
                for row in csv.DictReader(child.stdout, delimiter="\t"):
                    bad += bool(row["prequal.bad_frame"])
                    if not row["prequal.type"]:
                        continue
                    now = float(row["frame.time_epoch"])
                    first = now if first is None else first
                    last = now
                    kinds, ids, backends = (row[key].split(",") for key in fields[2:5])
                    if not len(kinds) == len(ids) == len(backends):
                        raise ValueError(f"unaligned decoded fields: {row}")
                    for kind, request_id, backend in zip(kinds, ids, backends):
                        key = row["tcp.stream"], kind, request_id, backend
                        if key in seen:
                            duplicates += 1
                            continue
                        seen.add(key)
                        name = NAMES[int(kind)]
                        counts[name] += 1
                        bins[int(now-first), int(backend), name] += 1
                code = child.wait()
            finally:
                if child.poll() is None:
                    child.terminate()
                    child.wait(timeout=10)
    errors = output.with_suffix(".tshark.log").read_text()
    if code or re.search(r"Lua:?\s+Error", errors):
        raise RuntimeError(f"TShark failed: {errors[-2000:]}")
    if not counts:
        raise ValueError(f'no complete RPCs decoded in {metadata["pcap"]}')
    result = {"decoded_unique_rpc_counts": dict(counts), "bad_frames": bad,
              "duplicate_pdu_observations_removed": duplicates,
              "first_decoded_epoch": first, "last_decoded_epoch": last,
              "decoded_span_s": last-first, "capture": metadata}
    output.with_suffix(".json").write_text(json.dumps(result, indent=2) + "\n")
    with output.with_suffix(".csv").open("w") as stream:
        writer = csv.writer(stream)
        writer.writerow(["second", "backend", "rpc_type", "count"])
        for key, count in sorted(bins.items()):
            writer.writerow([*key, count])
    fig, axes = plt.subplots(2, 1, figsize=(11, 6), constrained_layout=True)
    seconds = range(max(key[0] for key in bins)+1)
    for name in ("QUERY", "PROBE", "TELEMETRY"):
        axes[0].plot(list(seconds), [sum(value for (t, _, kind), value in bins.items()
                                       if t == second and kind == name) for second in seconds],
                     label=name)
    axes[0].set(xlabel="Seconds from first decoded RPC", ylabel="Requests / 1s bin")
    axes[0].legend()
    routed = [sum(v for (_, server, kind), v in bins.items()
                  if server == backend and kind == "QUERY") for backend in range(metadata["servers"])]
    axes[1].bar(range(metadata["servers"]), routed)
    axes[1].set(xlabel="Backend", ylabel="Sampled QUERY requests")
    fig.suptitle(f'{metadata["policy"]}, {metadata["load"]:.0%}, seed {metadata["seed"]}\n'
                 "Bounded packet sample; TCP retransmission annotations are not request failures")
    fig.savefig(output.with_suffix(".png"), dpi=150)
    plt.close(fig)
    return result


def analyze_trial(trial, output):
    records = []
    for path in Path(trial["path"]).glob("client-*.csv"):
        with path.open() as stream:
            records.extend(csv.DictReader(stream))
    if not records:
        raise ValueError(f'no request records in {trial["path"]}')
    report = {"trial": trial["path"], "seed": trial["seed"], "phases": [],
              "transport_counter_scope": "Whole client lifetime, including startup, warmup and drain; "
                                         "not phase-specific rates",
              "lifetime_transport_counters": {"probe_sent": 0, "probe_received": 0, "probe_failed": 0,
                                               "telemetry_sent": 0, "telemetry_received": 0,
                                               "telemetry_failed": 0}}
    for path in Path(trial["path"]).glob("client-*.log"):
        text = path.read_text()
        patterns = [(r"probes\s+sent=(\d+)", ("probe_sent",)),
                    (r"probe_replies received=(\d+) failed=(\d+)", ("probe_received", "probe_failed")),
                    (r"telemetry sent=(\d+) received=(\d+) failed=(\d+)",
                     ("telemetry_sent", "telemetry_received", "telemetry_failed"))]
        for pattern, keys in patterns:
            match = re.search(pattern, text)
            if not match:
                raise ValueError(f"missing transport counters in {path}")
            for key, value in zip(keys, match.groups()):
                report["lifetime_transport_counters"][key] += int(value)
    for phase in trial["phases"]:
        rows = [r for r in records if r["policy"] == phase["policy"] and
                (phase["start_s"]+trial["warmup_s"])*1e6 <= int(r["scheduled_us"]) < phase["end_s"]*1e6]
        if not rows:
            raise ValueError(f"empty diagnostic phase: {phase}")
        grouped = defaultdict(list)
        for row in rows:
            grouped[int(row["scheduled_us"])//1000000].append(row)
        times = sorted(grouped)
        fig, axes = plt.subplots(2, 2, figsize=(12, 7), constrained_layout=True)
        counts = Counter(int(r["server"]) for r in rows if int(r["server"]) >= 0)
        axes[0, 0].bar(list(counts), list(counts.values()))
        axes[0, 0].set(xlabel="Backend", ylabel="Routed queries", title="Post-warmup routing")
        pooled = phase["policy"] in ("prequal", "linear", "c3")
        age_key = "selected_probe_age_us" if pooled else "selected_cache_age_us"
        ages = [float(r[age_key])/1000 for r in rows if float(r[age_key]) >= 0]
        if ages:
            axes[0, 1].hist(ages, bins=40)
        axes[0, 1].set(xlabel="Selected report age (ms)", ylabel="Selections",
                       title="Pool/cache age (not TCP retransmissions)")
        if pooled:
            axes[1, 0].plot(times, [np.mean([int(r["pool_occupancy"]) for r in grouped[t]]) for t in times])
            axes[1, 0].set(xlabel="Trial seconds", ylabel="Mean pool occupancy")
            axes[1, 1].plot(times, [
                np.mean([int(r["selected_probe_uses"]) > 0 for r in grouped[t]]) for t in times],
                label="Previously used selected probe")
            axes[1, 1].plot(times, [
                np.mean([int(r["pool_fallback"]) for r in grouped[t]]) for t in times], label="Pool fallback")
            axes[1, 1].legend()
            observations = defaultdict(list)
            for row in rows:
                observations[int(row["logical_client"])].append(
                    (int(row["dispatch_us"]), int(row["pool_expired_total"])))
            expiry = Counter()
            for client_rows in observations.values():
                previous = None
                for dispatch, total in sorted(client_rows):
                    if previous is not None:
                        if total < previous:
                            raise ValueError("pool expiry counter decreased within a client phase")
                        expiry[dispatch // 1000000] += total - previous
                    previous = total
            expiry_axis = axes[1, 0].twinx()
            expiry_axis.plot(sorted(expiry), [expiry[t] for t in sorted(expiry)],
                             color="tab:red", alpha=.6)
            expiry_axis.set_ylabel("Observed expiry removals / 1s bin", color="tab:red")
        axes[1, 1].set(xlabel="Trial seconds", ylabel="Fraction of selections")
        reused = sum(int(r.get("selected_probe_uses", -1)) > 0 for r in rows)
        item = {"policy": phase["policy"], "load": phase["load"], "requests": len(rows),
                "reused_probe_selections": reused,
                "observed_expiry_removals": sum(expiry.values()) if pooled else None,
                "selected_age_p50_ms": float(np.median(ages)) if ages else None,
                "selected_age_p99_ms": float(np.percentile(ages, 99)) if ages else None,
                "routing_counts": dict(counts),
                "note": "Reuse is prior uses at selection, not a reconstruction from TCP packets. "
                        "Expiry deltas exclude each client's first observation and include gaps "
                        "between selections; expiry is not a stale latency estimate."}
        report["phases"].append(item)
        fig.suptitle(f'{phase["policy"]}, {phase["load"]:.0%}, seed {trial["seed"]}; diagnostic run')
        fig.savefig(output / f'{phase["policy"]}-{phase["load"]:g}-pool-routing.png', dpi=150)
        plt.close(fig)
    (output / "transport-pool-summary.json").write_text(json.dumps(report, indent=2) + "\n")
    return report


def analyze(manifest_path):
    manifest_path = Path(manifest_path)
    manifest = json.loads(manifest_path.read_text())
    if manifest["status"] != "complete":
        raise ValueError("offline diagnostics require completed measurements")
    root = manifest_path.parent / "network-analysis"
    root.mkdir(exist_ok=False)
    for trial in manifest["trials"]:
        output = root / Path(trial["path"]).name
        output.mkdir()
        analyze_trial(trial, output)
        for path in sorted(Path(trial["path"]).glob("*.capture.json")):
            decode_capture(json.loads(path.read_text()), output / path.name.removesuffix(".capture.json"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    analyze(parser.parse_args().manifest)
