"""Exercise the shipped worker with two generated voices. Never uses a microphone."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import re
import statistics
import sys
import tempfile
import threading
import time
import wave

RATE = 16000
TRACKS = ("microphone", "system")
KEYWORDS = ({"meeting", "monday", "report", "sales", "budget"},
            {"order", "friday", "price", "shipping", "customer"})


def peak_mib():
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD),
                        ("peak", ctypes.c_size_t), ("rest", ctypes.c_size_t * 7)]
        data = Counters()
        if not ctypes.windll.psapi.GetProcessMemoryInfo(ctypes.c_void_p(-1), ctypes.byref(data), ctypes.sizeof(data)):
            raise ctypes.WinError()
        return round(data.peak / 2**20, 1)
    import resource
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(peak / (2**20 if sys.platform == "darwin" else 1024), 1)


def samples(path, rate):
    with wave.open(str(path), "rb") as source:
        if (source.getnchannels(), source.getsampwidth(), source.getframerate()) != (1, 2, RATE):
            raise ValueError("Expected 16 kHz mono PCM16 test WAV")
        raw = source.readframes(10 * RATE).ljust(20 * RATE, b"\0")
    if rate == RATE:
        return raw
    # Generate source samples without importing the worker's resampler early.
    import array
    signal = array.array("h", raw)
    return array.array("h", (signal[i * RATE // rate] for i in range(10 * rate))).tobytes()


def prepare(root, inputs, repeats, rate, alternating):
    rows = []
    for sec in range(repeats * 10):
        events = []
        for i, track in enumerate(TRACKS):
            path = root / f"{track}-{sec}.wav"
            offset = (sec % 10) * 2 * rate
            raw = inputs[i][offset:offset + 2 * rate]
            if alternating and (sec // 10) % 2 != i:
                raw = bytes(len(raw))
            with wave.open(str(path), "wb") as dest:
                dest.setparams((1, 2, rate, 0, "NONE", ""))
                dest.writeframes(raw)
            events.append({"kind": "audio_chunk", "track": track, "sequence": sec,
                           "file": path.name, "start_seconds": sec, "end_seconds": sec + 1,
                           "sample_count": rate, "sample_rate": rate,
                           "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
        rows.append("".join(json.dumps(e) + "\n" for e in events))
    rows[-1] += json.dumps({"kind": "capture_stopped", "at_seconds": len(rows)}) + "\n"
    rows[-1] += json.dumps({"kind": "capture_finalized"}) + "\n"
    return rows


def percentile(values, fraction):
    return round(sorted(values)[max(0, math.ceil(len(values) * fraction) - 1)], 3) if values else None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--lab", type=Path, help="Override the worker source only for local development")
    parser.add_argument("--microphone", type=Path, required=True)
    parser.add_argument("--system", type=Path, required=True)
    parser.add_argument("--callhome", type=Path, help="Run the optional shipped speaker estimates alongside ASR")
    parser.add_argument("--english", type=Path, help="Optional verified preview English model")
    parser.add_argument("--repeats", type=int, default=6)
    parser.add_argument("--source-rate", type=int, default=48000)
    parser.add_argument("--pace", action="store_true")
    parser.add_argument("--alternating", action="store_true")
    parser.add_argument("--mode", default="english")
    parser.add_argument("--require-live", action="store_true")
    args = parser.parse_args()
    if args.repeats < 2:
        parser.error("Use at least two 10-second intervals")
    config = json.loads(args.config.read_text(encoding="utf-8-sig"))
    lab = args.lab.resolve() if args.lab else Path(config["worker_script"]).resolve().parent
    if args.callhome:
        config["callhome_model"] = str(args.callhome.resolve(strict=True))
    if args.english:
        config["preview_english_path"] = str(args.english.resolve())
    if args.lab:
        config["registry_path"] = str(lab / "models.json")
    sys.path.insert(0, str(lab))
    from sttbench import local_worker
    from sttbench.manifest import read_json, write_json
    local_worker.disable_network()
    inputs = [samples(file, args.source_rate) for file in [args.microphone, args.system]]
    with tempfile.TemporaryDirectory(prefix="oats-live-test-") as temporary:
        root = Path(temporary)
        session, job = root / "capture", root / "job"
        session.mkdir()
        job.mkdir()
        write_json(root / "runtime.json", config)
        write_json(session / "session.json", {"session_id": "synthetic"})
        write_json(job / "request.json", {"job_id": "demo", "session_dir": str(session),
                   "profile": "nemotron-20", "workflow_role": "live-final", "language_mode": args.mode})
        events = prepare(session, inputs, args.repeats, args.source_rate, args.alternating)
        duration = len(events)
        timeline = session / "timeline.jsonl"
        timeline.touch()
        first = {}
        progress = []
        stop = threading.Event()
        failures = []
        published = 0

        def observe():
            nonlocal published
            path = job / "live-progress.json"
            last = None
            try:
                with timeline.open("a", encoding="utf-8") as out:
                    while not stop.is_set():
                        elapsed = time.perf_counter() - start
                        while published < duration and elapsed >= published + 1:
                            out.write(events[published])
                            out.flush()
                            published += 1
                        try:
                            stamp = path.stat().st_mtime_ns
                            if stamp != last:
                                state = read_json(path)
                                last = stamp
                                now = time.perf_counter() - start
                                for row in state["live_partials"]:
                                    if row["text"].strip():
                                        first.setdefault(row["source_track"], round(now, 3))
                                seconds = state["processed_audio_seconds"]
                                if seconds > 0:
                                    progress.append((seconds, max(0, now - seconds)))
                        except (FileNotFoundError, PermissionError):
                            pass
                        stop.wait(.04)
            except Exception as exc:
                failures.append(exc)
                (job / "stop.request").touch()

        if not args.pace:
            timeline.write_text("".join(events), encoding="utf-8")
        start = time.perf_counter()
        if args.pace:
            observer = threading.Thread(target=observe, daemon=True)
            observer.start()
        try:
            result = local_worker.run(root / "runtime.json", job / "request.json")
            wall = time.perf_counter() - start
        finally:
            stop.set()
            if args.pace:
                observer.join(timeout=2)
        if failures:
            raise failures[0]
        if result["state"] != "complete" or not result.get("stream_id"):
            raise RuntimeError(result.get("error", "Worker did not complete in streaming mode"))
        load = result["model_startup"]["timing"]["load_seconds"]
        lag = [delay for sec, delay in progress if sec > 10]
        last = [delay for sec, delay in progress if sec > duration - 10]
        coverage = []
        hits = []
        for i, track in enumerate(TRACKS):
            segments = [seg for seg in result["segments"] if seg["source_track"] == track]
            cursor = 0
            for seg in segments:
                if seg["start_seconds"] != cursor or seg.get("provisional"):
                    raise RuntimeError("Uncommitted words, overlap or uncovered audio")
                cursor = seg["end_seconds"]
            if cursor != duration:
                raise RuntimeError("Incomplete audio coverage")
            coverage.append(cursor)
            words = re.findall(r"[a-z]+", " ".join(seg["text"] for seg in segments).lower())
            hits.append(sum(min(words.count(word), args.repeats) for word in KEYWORDS[i]))
            if set(words) & KEYWORDS[1-i]:
                raise RuntimeError("Words from the other source leaked into this track")
        metrics = dict(arch=platform.machine(), paced=args.pace, alternating=args.alternating, language=args.mode,
                       duration=duration, source_rate=args.source_rate, coverage=coverage, paired_seconds=round(wall, 3),
                       model_load_s=round(load, 3), peak_mib=peak_mib(), keywords=hits,
                       engine=result["segments"][0]["model_id"], version=result["segments_revision"])
        if args.callhome:
            metrics["speaker_estimates"] = result.get("live_speaker_error") or "available"
        if args.pace:
            metrics.update(first_partial_s=first, lag_after_10s_p50=percentile(lag, .5),
                           lag_after_10s_p95=percentile(lag, .95), lag_final_10s_p95=percentile(last, .95),
                           finish_s=round(wall-duration, 3), observations=len(progress))
        else:
            metrics.update(warm_fraction=round((wall - load) / duration, 3))
        print("Live result", json.dumps(metrics), flush=True)
        if any(hit < 3 * (args.repeats if not args.alternating else (args.repeats + 1 - i)//2)
               for i, hit in enumerate(hits)):
            raise RuntimeError("Too few keywords for a live call")
        if args.require_live:
            if args.mode == "english" and metrics["engine"] != "zipformer":
                raise RuntimeError("Expected the fast English preview engine")
            if args.pace:
                if len(first) != 2 or not last or statistics.median(last) > 2 or wall > duration + 4:
                    raise RuntimeError("Excessive delay in paced live transcription")
            elif wall - load >= duration:
                raise RuntimeError("Cannot keep up with both channels")


if __name__ == "__main__":
    main()
