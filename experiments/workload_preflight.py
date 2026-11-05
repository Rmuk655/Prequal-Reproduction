"""Audit saved workload dynamics before accepting an expensive reproduction."""

import argparse
import csv
import json
from pathlib import Path

from metrics.analysis import RequestSamples, iter_requests, validate_client_files


def assess(manifest_path, trial_index=0):
    manifest_path = Path(manifest_path).resolve()
    manifest = json.loads(manifest_path.read_text())
    if not 0 <= trial_index < len(manifest["trials"]):
        raise ValueError("trial index does not identify a completed trial")
    trial = manifest["trials"][trial_index]
    settings = manifest["settings"]
    validate_client_files(trial["path"], settings.get("client_processes") or settings["clients"])
    intervals = [(p["start_s"] + trial["warmup_s"], p["end_s"])
                 for p in trial["phases"]]
    samples = [RequestSamples(manifest["deadline_us"]) for _ in intervals]
    totals = [dict(successes=0, service_us=0., response_us=0., client_area_us=0.,
                   local_observations=0, local_zero=0, tied=0, ties=0,
                   server_rif_area=0., cpu_us=0.) for _ in intervals]
    for record in iter_requests(trial["path"]):
        scheduled = int(record["scheduled_us"])
        dispatch = int(record["dispatch_us"])
        status = int(record["status"])
        finish = max(dispatch, scheduled + float(record["latency_us"]))
        for index, ((start, end), phase) in enumerate(zip(intervals, trial["phases"])):
            total = totals[index]
            if status != 3:
                total["client_area_us"] += max(
                    0, min(finish, end * 1e6) - max(dispatch, start * 1e6)
                )
            if not (start * 1e6 <= scheduled < end * 1e6
                    and record["policy"] == phase["policy"]):
                continue
            samples[index].add(record)
            if status == 0:
                total["successes"] += 1
                total["service_us"] += float(record["service_time_us"])
                total["response_us"] += float(record["server_latency_us"])
            local = int(record.get("local_rif", -1))
            ties = int(record.get("minimum_ties", 0))
            if local >= 0 and ties > 0:
                total["local_observations"] += 1
                total["local_zero"] += local == 0
                total["tied"] += ties > 1
                total["ties"] += ties
    paths = sorted(Path(trial["path"]).glob("server-*.csv"))
    if len(paths) != settings["servers"]:
        raise ValueError("backend metrics do not cover the configured fleet")
    for path in paths:
        server = int(path.stem.split("-")[1])
        previous = None
        first = last = None
        with path.open(newline="") as stream:
            for record in csv.DictReader(stream, strict=True):
                time = (trial["server_starts_us"][server] + int(record["elapsed_us"])
                        - trial["start_us"]) / 1e6
                cpu, rif = int(record["cpu_us"]), int(record["rif"])
                first = time if first is None else first
                last = time
                if previous is not None:
                    before, before_cpu, before_rif = previous
                    if time <= before or cpu < before_cpu:
                        raise ValueError(f"nonmonotonic backend metrics: {path}")
                    for (start, end), total in zip(intervals, totals):
                        overlap = max(0, min(time, end) - max(before, start))
                        total["server_rif_area"] += before_rif * overlap
                        total["cpu_us"] += (cpu - before_cpu) * overlap / (time - before)
                previous = time, cpu, rif
        if first is None or any(first > start or last < end for start, end in intervals):
            raise ValueError(f"backend metrics do not cover measurement windows: {path}")
    factor = manifest.get("timing", {}).get("factor", 1)
    result = []
    for phase, (start, end), measured, total in zip(
        trial["phases"], intervals, samples, totals
    ):
        duration = end - start
        summary = measured.summarize(duration)
        if not total["successes"]:
            raise ValueError(f"no successful requests to assess service time: {phase}")
        mean_service = total["service_us"] / total["successes"]
        mean_response = total["response_us"] / total["successes"]
        if mean_service <= 0:
            raise ValueError(f"nonpositive mean service time: {phase}")
        qps = summary["requests"] / duration
        observations = total["local_observations"]
        result.append({
            "policy": phase["policy"], "load": phase["load"], "seed": trial.get("seed"),
            "requests": summary["requests"], "failures": summary["failures"],
            "window_wall_s": duration, "time_scale": factor,
            "qps_per_client": qps / settings["clients"],
            "qps_per_server": qps / settings["servers"],
            "mean_service_wall_ms": mean_service / 1000,
            "mean_server_response_wall_ms": mean_response / 1000,
            "p50_reference_ms": summary["p50_us"] / 1000 / factor,
            "p99_reference_ms": summary["p99_us"] / 1000 / factor,
            "mean_client_outstanding": (
                total["client_area_us"] / (duration * 1e6 * settings["clients"])
            ),
            "mean_server_rif_sampled": (
                total["server_rif_area"] / (duration * settings["servers"])
            ),
            "lambda_mean_server_response": qps / settings["servers"] * mean_response / 1e6,
            "work_cpu_in_allocations": (
                total["cpu_us"] / (duration * 1e6 * settings["servers"] * settings["allocation"])
            ),
            "local_observations": observations,
            "selected_local_zero_fraction": total["local_zero"] / observations if observations else None,
            "minimum_tie_fraction": total["tied"] / observations if observations else None,
            "mean_minimum_ties": total["ties"] / observations if observations else None,
            "antagonist_on_over_mean_service": settings["antagonist_on_ms"] * 1000 / mean_service,
            "antagonist_off_over_mean_service": settings["antagonist_off_ms"] * 1000 / mean_service,
        })
    return {
        "manifest": str(manifest_path), "manifest_status": manifest["status"],
        "trial_index": trial_index, "workers_per_backend": settings["workers"],
        "allocation_cores": settings["allocation"], "phases": result,
        "validation": "not established: compare these measurements with a declared reference workload",
        "notes": [
            "Client occupancy uses clipped dispatch-to-completion intervals, including failures "
            "and requests crossing phase boundaries; dropped requests are excluded.",
            "Server RIF uses sampled counters; lambda-times-response is a successful-response "
            "cohort estimate, not an exact Little's-law assertion at phase transitions.",
            "A zero client-local RIF does not establish an idle backend.",
            "Nominal-throughput or policy-ranking agreement alone does not validate workload fidelity.",
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--trial-index", type=int, default=0)
    parser.add_argument("--out", type=Path, required=True, help="new directory for JSON/CSV audit")
    args = parser.parse_args()
    report = assess(args.manifest, args.trial_index)
    args.out.mkdir(parents=True, exist_ok=False)
    (args.out / "workload-preflight.json").write_text(json.dumps(report, indent=2) + "\n")
    with (args.out / "workload-preflight.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(report["phases"][0]))
        writer.writeheader()
        writer.writerows(report["phases"])
    print(f'Saved {args.out}; workload fidelity is not established automatically', flush=True)


if __name__ == "__main__":
    main()
