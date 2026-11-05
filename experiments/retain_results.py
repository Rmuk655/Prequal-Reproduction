"""Keep plot inputs and summaries; prune certified raw data or losslessly compress it."""

import argparse
import csv
import gzip
import json
import math
from pathlib import Path
import shutil
import sys

from experiments.run_experiment import write_manifest


def summary_rows(path):
    with path.open(newline="") as stream:
        rows = list(csv.DictReader(stream, strict=True))
    if not rows or any(None in r or any(v is None for v in r.values()) for r in rows):
        raise ValueError(f"invalid or empty summary: {path}")
    if not {"policy", "load", "repeat", "p99_us"} <= rows[0].keys():
        raise ValueError(f"summary lacks plot fields: {path}")
    numeric = {"load", "repeat", "requests", "failures", "p50_us", "p90_us", "p99_us", "p999_us"}
    for row in rows:
        for key in numeric & row.keys():
            row[key] = float(row[key])
            if not math.isfinite(row[key]) or row[key] < 0:
                raise ValueError(f"invalid numeric summary {key}: {path}")
        for key in list(row):
            if key.endswith(("_timeout", "_censored")):
                if row[key] not in ("True", "False"):
                    raise ValueError(f"invalid summary boolean {key}: {path}")
                row[key] = row[key] == "True"
    return rows


def certified_summary(manifest, rows):
    expected = [
        (phase["policy"], float(phase["load"]), int(trial.get("repeat", 0)))
        for trial in manifest["trials"] for phase in trial["phases"]
    ]
    actual = [(row["policy"], float(row["load"]), int(row["repeat"])) for row in rows]
    return sorted(actual) == sorted(expected)


def preserve_figure6(manifest_path):
    from metrics.analysis import cpu_samples, figure6_latency_windows

    manifest_path = Path(manifest_path)
    manifest = json.loads(manifest_path.read_text())
    if manifest.get("figure") != "6" or manifest.get("status") != "complete":
        return
    root = manifest_path.parent
    # Keep historical images untouched; archive a clearly identified full-range view per seed.
    output = root / "archived-plot-inputs"
    output.mkdir(exist_ok=True)
    cpu_window = 5 if manifest["settings"].get("servers_per_core", 1) > 1 else 1
    for index, trial in enumerate(manifest["trials"]):
        destination = output / f"figure6-seed{index}-replot.json"
        if destination.exists():
            saved = json.loads(destination.read_text())
            if (saved.get("manifest", {}).get("trials") == manifest["trials"]
                    and saved.get("latency_points") and saved.get("cpu_points")):
                continue
        points = figure6_latency_windows(manifest, [index], 1)
        cpu = cpu_samples(trial, manifest["settings"]["allocation"], window_s=cpu_window)
        if not points or not cpu:
            raise ValueError(f"cannot preserve Figure 6 plot inputs: {manifest_path}")
        write_manifest(destination, {
            "version": 1, "manifest": manifest,
            "options": {
                "trial_index": index, "plot_name": f"figure6-seed{index}",
                "combine_seeds": False, "latency_window_s": 1, "reference_time": False,
                "cpu_window_s": cpu_window, "minimum_load": 0,
            },
            "latency_points": points, "cpu_points": cpu,
            "note": "Archived full-range wall-time view; original images are preserved separately.",
        })


def compact(manifest_path, apply=False, compress_uncertified=False):
    manifest_path = Path(manifest_path).resolve()
    root = manifest_path.parent
    manifest = json.loads(manifest_path.read_text())
    report_path = root / "retention.json"
    summary = root / "summary.csv"
    certified = False
    if summary.is_file() and manifest.get("trials"):
        rows = summary_rows(summary)
        certified = manifest.get("status") == "complete" and certified_summary(manifest, rows)
        if certified and manifest["figure"] == "6":
            covered = set()
            for bundle_path in root.rglob("figure6*-replot.json"):
                bundle = json.loads(bundle_path.read_text())
                if (bundle.get("version") == 1 and bundle.get("manifest", {}).get("trials")
                        == manifest["trials"] and bundle.get("latency_points")
                        and bundle.get("cpu_points")):
                    options = bundle["options"]
                    covered.update(range(len(manifest["trials"])) if options.get("combine_seeds")
                                   else [options.get("trial_index", 0)])
            certified = covered == set(range(len(manifest["trials"])))
        if certified and apply and manifest["figure"] == "7":
            write_manifest(root / "figure7-summary-replot.json", {
                "version": 1, "figure": "7", "summary": rows,
                "settings": manifest["settings"], "timing": manifest.get("timing", {}),
                "limitation": "per-repeat summary plots only; arbitrary request rebinning unavailable",
            })
    directories = {root / "calibration"}
    for trial in manifest.get("trials", []):
        directory = Path(trial["path"])
        if not directory.is_absolute():
            directory = root / directory
        if not directory.exists():
            # Moved archives commonly retain the original absolute paths.
            directory = root / Path(trial["path"]).name
        directory = directory.resolve()
        if not directory.is_relative_to(root) or directory == root:
            raise ValueError(f"refusing raw cleanup outside this result: {directory}")
        directories.add(directory)
    if report_path.exists():
        prior = json.loads(report_path.read_text())
    else:
        prior = {}
    deleted = compressed = before = after = 0
    for directory in sorted(directories):
        if directory.is_symlink() or not directory.is_dir():
            continue
        paths = sorted(p for p in directory.iterdir() if p.is_file() and not p.is_symlink()
                       and (p.match("client-*.csv") or p.match("client-*.csv.gz")
                            or p.match("server-*.csv") or p.match("server-*.csv.gz")
                            or p.suffix == ".pcap"
                            or (p.suffix == ".log" and p.stat().st_size == 0)))
        for path in paths:
            size = path.stat().st_size
            before += size
            if certified or (path.suffix == ".log" and size == 0):
                if apply:
                    path.unlink()
                deleted += 1
            elif compress_uncertified and path.match("client-*.csv"):
                destination = path.with_suffix(path.suffix + ".gz")
                if destination.exists():
                    raise ValueError(f"plain/compressed duplicate requires inspection: {path}")
                if apply:
                    temporary = destination.with_suffix(".gz.tmp")
                    with path.open("rb") as source, gzip.open(temporary, "wb", compresslevel=1) as out:
                        shutil.copyfileobj(source, out, length=1024 * 1024)
                    # Exhaust and verify the gzip stream against the source before unlinking it.
                    with path.open("rb") as source, gzip.open(temporary, "rb") as packed:
                        while True:
                            block = source.read(1024 * 1024)
                            if packed.read(len(block) or 1) != block:
                                raise ValueError(f"compressed verification failed: {path}")
                            if not block:
                                break
                    temporary.replace(destination)
                    after += destination.stat().st_size
                    path.unlink()
                compressed += 1
                if not apply:
                    after += size
            else:
                after += size
    report = {
        "mode": "summaries" if certified else "raw-preserved",
        "applied": apply, "files_deleted": deleted, "files_compressed": compressed,
        "bytes_before": before, "bytes_after": after,
        "bytes_reclaimed": before - after if apply else 0,
        "previous_bytes_reclaimed": prior.get("previous_bytes_reclaimed", 0)
        + prior.get("bytes_reclaimed", 0),
        "preserved": "charts, summaries, replot inputs, manifests, diagnostic JSON/CSV and logs",
        "limitation": "pruned rows cannot support new raw-level analyses or different Figure 6 bins",
    }
    if apply:
        write_manifest(report_path, report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path, help="result directory or manifest")
    parser.add_argument("--apply", action="store_true", help="otherwise only report planned actions")
    parser.add_argument("--compress-uncertified", action="store_true",
                        help="losslessly preserve raw files lacking certified plot summaries")
    parser.add_argument("--prepare-figure6", action="store_true",
                        help="stream legacy Figure 6 rows into plot inputs before pruning")
    args = parser.parse_args()
    path = args.path.resolve()
    manifests = [path] if path.is_file() else sorted(path.rglob("manifest.json"))
    total = {"runs": 0, "files_deleted": 0, "files_compressed": 0, "bytes_reclaimed": 0}
    errors = []
    for manifest in manifests:
        try:
            if args.apply and args.prepare_figure6:
                preserve_figure6(manifest)
            report = compact(manifest, args.apply, args.compress_uncertified)
        except (ValueError, OSError) as error:
            errors.append({"manifest": str(manifest), "error": str(error)})
            print(f"Preserved {manifest}: {error}", file=sys.stderr)
            continue
        total["runs"] += 1
        for key in ("files_deleted", "files_compressed", "bytes_reclaimed"):
            total[key] += report[key]
    print(json.dumps({**total, "preserved_with_errors": errors}, indent=2))


if __name__ == "__main__":
    main()
