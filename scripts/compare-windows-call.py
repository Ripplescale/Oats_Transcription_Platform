"""Compare two trusted local Oats installs against the same generated 60-second call.

Requires a configured Trelis install, its matching release checkout, an English
preview, and two short synthetic WAV files. Starts only the speech workers. All job files live in a temporary folder.
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import statistics
import subprocess
import sys
import tempfile
import time


class Memory(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("load", ctypes.c_uint32),
                ("total", ctypes.c_uint64), ("available", ctypes.c_uint64),
                ("remaining", ctypes.c_uint64 * 5)]


class Counters(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("faults", ctypes.c_uint32),
                ("peak", ctypes.c_size_t), ("current", ctypes.c_size_t),
                ("other", ctypes.c_size_t * 4), ("commit", ctypes.c_size_t),
                ("peak_commit", ctypes.c_size_t), ("private_commit", ctypes.c_size_t)]


def available_gib():
    state = Memory()
    state.size = ctypes.sizeof(state)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(state)):
        raise ctypes.WinError()
    return round(state.available / 2**30, 2)


def measure():
    state = Counters()
    handle = ctypes.c_void_p(-1)
    if not ctypes.windll.psapi.GetProcessMemoryInfo(handle, ctypes.byref(state), ctypes.sizeof(state)):
        raise ctypes.WinError()
    return [round(getattr(state, field) / 2**20, 1)
            for field in ("current", "peak", "private_commit", "peak_commit")]


def checkpoint_trial(lab, runtime, request):
    """Read our own memory at the same audio positions on both engines."""
    sys.path.insert(0, str(lab))
    from sttbench import local_worker

    original = local_worker.write_json
    points = {}
    peak = [0, 0]

    def checkpoint(path, data):
        if original(path, data) is False:
            return False
        if Path(path).name != "status.json":
            return
        resident, high, commit, max_commit = measure()
        peak[0] = max(peak[0], high)
        peak[1] = max(peak[1], max_commit)
        position = min(data.get("cursors", {}).get(t, 0) for t in ("microphone", "system"))
        for boundary in (30, 40, 50):
            if position >= boundary and boundary not in points:
                points[boundary] = [position, resident, commit]

    local_worker.disable_network()
    local_worker.write_json = checkpoint
    try:
        status = local_worker.run(runtime, request)
    finally:
        local_worker.write_json = original
    if status["state"] != "complete":
        raise RuntimeError("The matched speech worker failed")
    if len(points) != 3 or len({p[0] for p in points.values()}) != 3:
        raise RuntimeError(f"Need three distinct audio positions, got {points}")
    (request.parent / "memory.json").write_text(
        json.dumps(dict(points=list(points.values()), peak=peak)), encoding="ascii")


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def trial(root, cfg, speaker, bench, inputs, streaming, meeting_lab):
    profile = "nemotron-20" if streaming else "trelis-auto"
    model = "zipformer" if streaming else "trelis"
    config = read(cfg)
    if config.get("network_inference") is not False:
        raise ValueError("Use an offline runtime")
    if streaming and not config.get("preview_english_path"):
        raise ValueError("The second runtime needs the English pack")
    options = config["models"]["nemotron" if streaming else "trelis"]
    python = options.get("python_executable") or config["python_executable"]
    if streaming:
        lab = Path(config["worker_script"]).resolve(strict=True).parent
    else:
        # The app uses the worker embedded in the release for a new meeting.
        # The older scripts next to the model files may use a different engine.
        lab = meeting_lab.resolve(strict=True)
        if not (lab / "sttbench/local_worker.py").is_file():
            raise FileNotFoundError("Pass the stt_lab folder of the matching release")
        config["registry_path"] = str((lab / "models.json").resolve(strict=True))
        options.setdefault("meeting_direct_openvino", True)
    config["callhome_model"] = str(speaker)
    capture, job = root / "capture", root / "job"
    capture.mkdir(parents=True)
    job.mkdir()
    (capture / "session.json").write_text(json.dumps({"session_id": "synthetic"}), encoding="utf-8")
    request = dict(job_id="comparison", session_dir=str(capture), profile=profile,
                   workflow_role="live-final", language_mode="english")
    runtime, req = root / "runtime.json", job / "request.json"
    runtime.write_text(json.dumps(config), encoding="utf-8")
    req.write_text(json.dumps(request), encoding="utf-8")
    events = bench["prepare"](capture, inputs, 6, 48000, False)
    timeline = capture / "timeline.jsonl"
    timeline.touch()
    start_free = available_gib()
    if start_free < 8:
        raise RuntimeError("Insufficient spare RAM for a controlled comparison")
    command = [python, "-I", "-B", str(Path(__file__).resolve()), "--checkpoints",
               str(lab), str(runtime), str(req)]
    first, stamps = {}, {}
    status = job / "status.json"
    paths = [(status, "segments"), (job / "live-progress.json", "live_partials")]
    start = time.perf_counter()
    index = 0
    with timeline.open("a", encoding="utf-8") as out, subprocess.Popen(command, cwd=root) as child:
        try:
            while child.poll() is None:
                wall = time.perf_counter() - start
                if wall > 180 or available_gib() < 4:
                    raise RuntimeError("Time or spare memory limit reached in the synthetic test")
                while index < len(events) and wall >= index + 1:
                    out.write(events[index])
                    out.flush()
                    index += 1
                for path, key in paths:
                    try:
                        stamp = path.stat().st_mtime_ns
                        if stamp == stamps.get(path):
                            continue
                        rows = read(path).get(key, [])
                        stamps[path] = stamp
                        for row in rows:
                            if row.get("text", "").strip():
                                first.setdefault(row["source_track"], round(time.perf_counter() - start, 3))
                    except (FileNotFoundError, PermissionError):
                        pass
                time.sleep(.05)
            elapsed = time.perf_counter() - start
        finally:
            if child.poll() is None:
                (job / "stop.request").touch()
                try:
                    child.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    child.terminate()
                    child.wait(timeout=15)
    result = read(status)
    if child.returncode or result["state"] != "complete" or index != 60:
        raise RuntimeError(result.get("error") or "The speech job did not complete")
    if result.get("live_speaker_error"):
        raise RuntimeError("The speaker check failed")
    targets, numbered = [], 0
    for track, keywords in zip(bench["TRACKS"], bench["KEYWORDS"]):
        rows = [row for row in result["segments"] if row["source_track"] == track]
        cursor = 0
        for row in rows:
            if row["start_seconds"] != cursor or row["model_id"] != model:
                raise RuntimeError("Unexpected segment gap or engine")
            cursor = row["end_seconds"]
            if row.get("live_speakers", {}).get("slots"):
                if track != "system":
                    raise RuntimeError("Speaker estimate on the wrong track")
                numbered += 1
        if cursor != 60:
            raise RuntimeError("Incomplete input coverage")
        words = re.findall("[a-z]+", " ".join(row["text"] for row in rows).lower())
        targets.append(sum(min(words.count(word), 6) for word in keywords))
    if not min(targets) or not numbered or set(first) != set(bench["TRACKS"]):
        raise RuntimeError(f"Check target words {targets}, speakers {numbered}, first words {first}")
    metrics = read(job / "memory.json")
    steady = metrics["points"]
    if any(sample[1] < 100 for sample in steady):
        raise RuntimeError("Confirm measurements are from the recognizer")
    implementations = sorted({impl for row in result["segments"]
                              if (impl := row.get("recognition", {}).get("provenance", {}).get("implementation"))})
    report = dict(engine=model, implementations=implementations, available_gib=start_free,
                  coverage=[60, 60], keywords=targets,
                  first_s=first, numbered_segments=numbered, finish_s=round(elapsed - 60, 3),
                  positions_s=[s[0] for s in steady], samples=len(steady),
                  median_mib=round(statistics.median(r[1] for r in steady), 1),
                  peak_mib=metrics['peak'][0],
                  median_commit_mib=round(statistics.median(r[2] for r in steady), 1),
                  peak_commit_mib=metrics['peak'][1])
    print("Matched worker", json.dumps(report), flush=True)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("installed", "preview", "microphone", "system", "callhome"):
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument("--meeting-lab", type=Path, required=True,
                        help="The stt_lab directory from the installed app's trusted release source")
    args = parser.parse_args()
    if os.name != "nt" or shutil.disk_usage(tempfile.gettempdir()).free < 3 * 2**30:
        raise RuntimeError("Use Windows with 3 GiB free disk space")
    bench = runpy.run_path(str(Path(__file__).with_name("qualify-live-call.py")))
    inputs = [bench["samples"](p, 48000) for p in (args.microphone, args.system)]
    if inputs[0] == inputs[1]:
        raise ValueError("Use two different generated voices")
    speaker = args.callhome.resolve(strict=True)
    configs = [p.resolve(strict=True) for p in (args.installed, args.preview)]
    original = [p.read_bytes() for p in configs]
    print("Matched audio", [hashlib.sha256(raw).hexdigest() for raw in inputs], flush=True)
    with tempfile.TemporaryDirectory(prefix="oats-compare-") as directory:
        results = [trial(Path(directory) / str(i), cfg, speaker, bench, inputs, bool(i), args.meeting_lab)
                   for i, cfg in enumerate(configs)]
    if [p.read_bytes() for p in configs] != original:
        raise RuntimeError("A runtime changed while measuring")
    saved = results[0]["median_mib"] - results[1]["median_mib"]
    print("Matched savings", json.dumps(dict(resident_mib=round(saved, 1),
          percent=round(100 * saved / results[0]["median_mib"], 1))), flush=True)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--checkpoints"]:
        checkpoint_trial(*map(Path, sys.argv[2:]))
    else:
        main()
