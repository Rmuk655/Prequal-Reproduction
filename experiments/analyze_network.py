"""Offline RPC/pool diagnostics. Run only after all experiment measurements finish."""

import argparse
from collections import Counter, defaultdict
from contextlib import ExitStack
import csv
import hashlib
import importlib.util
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


def routing_rates(rows, start_s, end_s, servers):
    duration = end_s - start_s
    if duration <= 0 or servers < 1:
        raise ValueError("routing rates require a positive window and server count")
    totals = np.zeros(servers)
    full_seconds = int(duration)
    bins = np.zeros((servers, max(1, full_seconds)))
    for row in rows:
        server = int(row["server"])
        if server < 0:
            continue
        if server >= servers:
            raise ValueError(f"routing destination outside fleet: {server}")
        second = (int(row["scheduled_us"]) / 1e6 - start_s)
        if not 0 <= second < duration:
            raise ValueError("routing record outside measurement window")
        totals[server] += 1
        if second < max(1, full_seconds):
            bins[server, int(second)] += 1
    median = np.median(bins, axis=1)
    if full_seconds == 0:
        median /= duration
    return totals / duration, median


def decode_capture(metadata, output, query_events=False):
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
    with ExitStack() as stack:
        errors = stack.enter_context(output.with_suffix(".tshark.log").open("w"))
        queries = None
        if query_events:
            queries = csv.writer(stack.enter_context(output.with_suffix(".queries.csv").open("w")))
            queries.writerow(["epoch", "backend", "request_id", "tcp_stream"])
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
                        if queries is not None and name == "QUERY":
                            queries.writerow([now, backend, request_id, row["tcp.stream"]])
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
    with Path(metadata["pcap"]).open("rb") as stream:
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    capture_seconds = (metadata["end_epoch"] - metadata["start_epoch"]
                       if "end_epoch" in metadata and "start_epoch" in metadata else last-first)
    if capture_seconds <= 0:
        raise ValueError("capture must have a positive duration to report request rates")
    result = {"decoded_unique_rpc_counts": dict(counts), "bad_frames": bad,
              "duplicate_pdu_observations_removed": duplicates,
              "first_decoded_epoch": first, "last_decoded_epoch": last,
              "decoded_span_s": last-first, "capture": metadata,
              "capture_duration_s": capture_seconds, "decoder_command": command,
              "lua_script_sha256": hashlib.sha256((ROOT / "metrics/prequal_rpc.lua").read_bytes()).hexdigest(),
              "pcap_sha256": digest.hexdigest(),
              "data_source": "Lua-decoded packet capture only; no client CSV metrics"}
    if query_events:
        result["query_events_csv"] = str(output.with_suffix(".queries.csv"))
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
    axes[1].bar(range(metadata["servers"]), np.array(routed) / capture_seconds)
    axes[1].set(xlabel="Backend", ylabel="Mean application requests / second",
                title=f"Routing during the {capture_seconds:.2f}-second packet sample")
    fig.suptitle(f'{metadata["policy"]}, {metadata["load"]:.0%}, seed {metadata["seed"]}\n'
                 "Bounded packet sample; TCP retransmission annotations are not request failures")
    fig.savefig(output.with_suffix(".png"), dpi=150)
    plt.close(fig)
    return result


def analyze_trial(trial, output, pool_size=None):
    spec = importlib.util.spec_from_file_location("analysis", ROOT / "metrics/analysis.py")
    analysis = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(analysis)
    records = analysis.read_requests(trial["path"])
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
        captures = []
        for path in sorted(output.glob(f'network-{phase["policy"]}-*.json')):
            capture = json.loads(path.read_text())
            if "decoded_unique_rpc_counts" in capture:
                captures.append((path, capture))
        if captures:
            fig = plt.figure(figsize=(12, 10), constrained_layout=True)
            grid = fig.add_gridspec(3, 2)
            axes = np.array([[fig.add_subplot(grid[i, j]) for j in range(2)] for i in range(2)])
            rpc_axis = fig.add_subplot(grid[2, :])
            for path, capture in captures:
                bins = Counter()
                with path.with_suffix(".csv").open() as stream:
                    for row in csv.DictReader(stream):
                        bins[int(row["second"]), row["rpc_type"]] += int(row["count"])
                seconds = range(max(t for t, _ in bins) + 1)
                for kind in ("QUERY", "PROBE", "TELEMETRY"):
                    rpc_axis.step(list(seconds), [bins[t, kind] for t in seconds],
                                  where="post", label=kind)
            rpc_axis.set(xlabel="Wall seconds from first decoded RPC",
                         ylabel="RPC requests / one-second bin",
                         title="Lua-decoded packet sample; edge bins can be partial")
            rpc_axis.legend()
            rpc_axis.ticklabel_format(axis="both", style="plain", useOffset=False)
        else:
            fig, axes = plt.subplots(2, 2, figsize=(12, 7), constrained_layout=True)
        counts = Counter(int(r["server"]) for r in rows if int(r["server"]) >= 0)
        servers = len(trial.get("server_starts_us", [])) or max(counts, default=0) + 1
        start_s, end_s = phase["start_s"] + trial["warmup_s"], phase["end_s"]
        means, medians = routing_rates(rows, start_s, end_s, servers)
        axes[0, 0].bar(range(servers), means, label="Mean over full post-warmup window")
        axes[0, 0].plot(range(servers), medians, "o", markersize=3, color="tab:orange",
                        label="Median over complete one-second bins")
        axes[0, 0].set(xlabel="Backend", ylabel="Application requests / second",
                       title=f"Routing rates: full {end_s - start_s:.1f} wall seconds after warmup")
        axes[0, 0].legend(fontsize=8)
        pooled = phase["policy"] in ("prequal", "linear", "c3")
        wrr = phase["policy"] == "wrr"
        wrr_recorded = wrr and any(float(r.get("wrr_selected_weight", -1)) >= 0 for r in rows)
        age_key = ("wrr_weight_report_age_us" if wrr else
                   "selected_probe_age_us" if pooled else "selected_cache_age_us")
        ages = [float(r.get(age_key, -1))/1000 for r in rows if float(r.get(age_key, -1)) >= 0]
        if ages:
            axes[0, 1].hist(ages, bins=40)
        else:
            axes[0, 1].text(.5, .5, "Selected report age not recorded" if phase["policy"] == "wrr"
                            else "Not applicable: no selected probe/cache report",
                            transform=axes[0, 1].transAxes, ha="center", va="center", wrap=True)
            axes[0, 1].set_xticks([])
            axes[0, 1].set_yticks([])
        axes[0, 1].set(xlabel="Selected report age (ms)", ylabel="Selections",
                       title="Age of telemetry used for WRR weights" if wrr else
                       "Pool/cache age (not TCP retransmissions)")
        if pooled:
            axes[1, 0].plot(times, [np.mean([int(r["pool_occupancy"]) for r in grouped[t]]) for t in times])
            capacity = pool_size if pool_size is not None else max(int(r["pool_occupancy"]) for r in rows)
            capacity = max(1, capacity)
            axes[1, 0].set_ylim(0, capacity * 1.05)
            axes[1, 0].set_yticks(np.linspace(0, capacity, 5))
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
            expiry_axis.set_ylim(0, max(1, max(expiry.values(), default=0)) * 1.05)
            expiry_axis.ticklabel_format(axis="both", style="plain", useOffset=False)
            axes[1, 1].set_ylim(0, 1)
        elif wrr_recorded:
            weights = [np.mean([float(r["wrr_selected_weight"]) for r in grouped[t]]) for t in times]
            axes[1, 0].plot(times, weights, label="Mean selected effective weight")
            axes[1, 0].set(xlabel="Trial seconds", ylabel="Selected weight (local normalized units)",
                           title="WRR selection-sampled weight history")
            share_axis = axes[1, 0].twinx()
            share_axis.plot(times, [
                np.mean([float(r["wrr_selected_weight_share"]) for r in grouped[t]])
                for t in times], color="tab:orange")
            share_axis.set(ylabel="Mean selected weight / healthy weight sum", ylim=(0, 1))
            share_axis.ticklabel_format(axis="both", style="plain", useOffset=False)
            axes[1, 0].set_ylim(bottom=0)
            axes[1, 1].plot(times, [
                np.mean([float(r["wrr_weights_cv"]) for r in grouped[t]]) for t in times],
                label="Mean healthy-weight CV")
            axes[1, 1].set(title="Weight spread and static fallback", ylabel="Weight CV",
                           xlabel="Trial seconds", ylim=(0, None))
            fallback_axis = axes[1, 1].twinx()
            fractions = []
            fallback_times = []
            for t in times:
                flags = [int(r["wrr_static_fallback"]) for r in grouped[t]
                         if int(r["wrr_static_fallback"]) >= 0]
                if flags:
                    fallback_times.append(t)
                    fractions.append(np.mean(flags))
            fallback_axis.plot(fallback_times, fractions, color="tab:orange",
                               label="Static-fallback fraction")
            fallback_axis.set(ylabel="Fraction using static fallback", ylim=(0, 1))
            fallback_axis.ticklabel_format(axis="both", style="plain", useOffset=False)
            axes[1, 1].legend(loc="upper left", fontsize=8)
            fallback_axis.legend(loc="upper right", fontsize=8)
        else:
            for ax in axes[1]:
                ax.text(.5, .5, "WRR weight history not recorded in this run" if wrr else
                        "Not applicable: this policy has no probe pool",
                        transform=ax.transAxes, ha="center", va="center", wrap=True)
                ax.set_xticks([])
                ax.set_yticks([])
        if not wrr_recorded:
            axes[1, 1].set(xlabel="Trial seconds", ylabel="Fraction of selections")
        for ax in axes.flat:
            if ax.has_data():
                ax.ticklabel_format(axis="both", style="plain", useOffset=False)
        reused = sum(int(r.get("selected_probe_uses", -1)) > 0 for r in rows)
        item = {"policy": phase["policy"], "load": phase["load"], "requests": len(rows),
                "reused_probe_selections": reused,
                "observed_expiry_removals": sum(expiry.values()) if pooled else None,
                "selected_age_p50_ms": float(np.median(ages)) if ages else None,
                "selected_age_p99_ms": float(np.percentile(ages, 99)) if ages else None,
                "routing_counts": dict(counts),
                "routing_mean_qps": means.tolist(), "routing_median_1s_qps": medians.tolist(),
                "routing_window_wall_s": end_s - start_s,
                "routing_median_note": "Includes zero-traffic bins; excludes the trailing partial "
                                       "second. For windows shorter than one second, uses that window.",
                "note": "Reuse is prior uses at selection, not a reconstruction from TCP packets. "
                        "Expiry deltas exclude each client's first observation and include gaps "
                        "between selections; expiry is not a stale latency estimate."}
        if wrr:
            item["wrr_diagnostics_recorded"] = wrr_recorded
            item["wrr_note"] = ("Weights are selected-destination observations, not full-fleet "
                                "snapshots or realized traffic shares. CV describes healthy weights "
                                "within the selecting client. Weight-report age tracks the report "
                                "actually used at recomputation, not the latest received report.")
            if wrr_recorded:
                item["mean_selected_weight"] = float(np.mean([
                    float(r["wrr_selected_weight"]) for r in rows]))
                flags = [int(r["wrr_static_fallback"]) for r in rows
                         if int(r["wrr_static_fallback"]) >= 0]
                item["static_fallback_fraction"] = float(np.mean(flags)) if flags else None
        report["phases"].append(item)
        fig.suptitle(f'{phase["policy"]}, {phase["load"]:.0%}, seed {trial["seed"]}; diagnostic run')
        fig.savefig(output / f'{phase["policy"]}-{phase["load"]:g}-diagnostics.png', dpi=150)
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
        analyze_trial(trial, output, pool_size=manifest["settings"]["pool_size"])
        for path in sorted(Path(trial["path"]).glob("*.capture.json")):
            decode_capture(json.loads(path.read_text()), output / path.name.removesuffix(".capture.json"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path, nargs="?")
    parser.add_argument("--capture", type=Path, help="decode one saved .capture.json using Lua only")
    parser.add_argument("--out", type=Path, help="new output file prefix for --capture")
    args = parser.parse_args()
    if args.capture:
        if args.manifest or args.out is None:
            parser.error("--capture requires --out and cannot be combined with a manifest")
        for extension in (".json", ".csv", ".png", ".tshark.log"):
            if args.out.with_suffix(extension).exists():
                parser.error(f"output already exists: {args.out.with_suffix(extension)}")
        args.out.parent.mkdir(parents=True, exist_ok=True)
        decoded = decode_capture(json.loads(args.capture.read_text()), args.out)
        print(json.dumps({"counts": decoded["decoded_unique_rpc_counts"],
                          "capture_seconds": decoded["capture_duration_s"],
                          "chart": str(args.out.with_suffix(".png")),
                          "csv": str(args.out.with_suffix(".csv")),
                          "provenance": str(args.out.with_suffix(".json"))}, indent=2))
    elif args.manifest and args.out is None:
        analyze(args.manifest)
    else:
        parser.error("provide a manifest or --capture FILE --out PREFIX")
