"""Compare report JSONs without accessing or printing audio or transcript content."""
from __future__ import annotations

import argparse
from collections import defaultdict
import json
from pathlib import Path
from statistics import median

BUDGET_BYTES = 3_000_000_000


def analyze(trial, ref, pc):
    """Require identical input and model revision before making comparisons."""
    if not all(report.get("revision") and report["revision"] == ref["revision"]
               for report in (ref, trial, pc)):
        raise ValueError("Model identity differs")
    def inputs(report):
        return [(s["sample"], s["pcm"], s["language"], s["audio_s"], s["words"])
                for s in report["samples"]]
    if not inputs(ref) or inputs(trial) != inputs(ref) or inputs(pc) != inputs(ref):
        raise ValueError("Speech, prompt, order or reference changed")
    rows = trial["samples"]
    pairs = trial.get("pairs", [])
    measured_pairs = []
    seen = set()
    for pair in pairs:
        i, j = pair["indices"]
        if (not 0 <= i < j < len(rows) or (i, j) in seen or len(pair["text_hashes"]) != 2
                or len(pair["edits"]) != 2 or rows[i]["language"] != rows[j]["language"]
                or any(rows[k]["audio_s"] != 10 for k in (i, j))):
            raise ValueError("Invalid paired test")
        seen.add((i, j))
        measured_pairs.append(dict(
            samples=[rows[k]["sample"] for k in (i, j)],
            serial_estimate_s=round(rows[i]["seconds"] + rows[j]["seconds"], 3),
            measured_s=pair["seconds"], fits_window=pair["seconds"] < 10,
            same_as_separate=pair["text_hashes"] == [rows[k]["text_hash"] for k in (i, j)],
            same_as_reference=pair["text_hashes"] == [ref["samples"][k]["text_hash"] for k in (i, j)],
            edits=pair["edits"], reference_edits=[ref["samples"][k]["errors"] for k in (i, j)]))
    memory = [trial["loaded"], trial["warmup"], *rows, *pairs]
    if trial["host"] == "Darwin" and any(not m.get("physical_peak_mib") or
            not m.get("physical_mib") for m in memory):
        raise ValueError("Missing Apple physical memory measurement")
    peak = max(max(m["peak_mib"], m.get("physical_peak_mib", 0),
                   m.get("allocator", {}).get("peak_mib", 0)) for m in memory)
    active = max(max(m["rss_mib"], m.get("physical_mib", 0),
                     m.get("allocator", {}).get("reserved_mib", 0)) for m in rows + pairs)
    groups = defaultdict(lambda: dict(words=0, edits=0, original_edits=0, changed=0))
    regressions = []
    raw_differences = []
    for row, expected in zip(rows, ref["samples"]):
        group = groups[row["sample"].partition("/")[0]]
        group["words"] += row["words"]
        group["edits"] += row["errors"]
        group["original_edits"] += expected["errors"]
        group["changed"] += int(row["normalized_hash"] != expected["normalized_hash"])
        if row["errors"] > expected["errors"]:
            regressions.append(row["sample"])
        if row["text_hash"] != expected["text_hash"]:
            raw_differences.append(row["sample"])
    ten = [s["seconds"] for s in rows if s["audio_s"] == 10]
    pc_ten = [s["seconds"] for s in pc["samples"] if s["audio_s"] == 10]
    if len(ten) < 2:
        raise ValueError("Need two or more full ten-second windows")
    return {
        "host": trial["host"], "arch": trial["arch"], "mode": trial["mode"],
        "load_s": trial["load_s"], "first_decode_s": trial["warmup"]["seconds"],
        "repeat_stable": trial["warmup"]["text_hash"] == rows[0]["text_hash"],
        "active_high_mib": active, "process_peak_mib": peak,
        "active_worker_under_3gb": active * 2**20 < BUDGET_BYTES,
        "peak_worker_under_3gb": peak * 2**20 < BUDGET_BYTES,
        "median_10s": round(median(ten), 3), "windows_cpu_median_10s": round(median(pc_ten), 3),
        "pairs": measured_pairs,
        "all_measured_pairs_fit_10s": (all(item["fits_window"] for item in measured_pairs)
                                       if measured_pairs else None),
        "total_s": round(sum(row["seconds"] for row in rows), 3),
        "no_slower_than_windows_cpu": (median(ten) <= median(pc_ten)
            and sum(row["seconds"] for row in rows) <= sum(row["seconds"] for row in pc["samples"])),
        "changed_outputs": raw_differences, "more_word_errors": regressions, "groups": dict(groups),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reports", type=Path, help="Root of extracted Trelis report artifacts")
    args = parser.parse_args()
    data = [json.loads(p.read_bytes()) for p in args.reports.rglob("*.json")]
    ref, = [r for r in data if r["mode"] == "ref"]
    pc, = [r for r in data if r["mode"] == "ct2" and r["host"] == "Windows"]
    for report in data:
        print(json.dumps(analyze(report, ref, pc), sort_keys=True))


if __name__ == "__main__":
    main()
