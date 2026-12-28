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


def limit_this_worker(mebibytes):
    """Constrain only this synthetic test, without consuming the PC's free RAM."""
    if os.name != "nt" or not 128 <= mebibytes <= 2048:
        raise ValueError("Use 128 to 2048 MiB on Windows")
    import ctypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    process = ctypes.c_void_p(-1)
    allowed, system = ctypes.c_size_t(0), ctypes.c_size_t(0)
    if not kernel.GetProcessAffinityMask(process, ctypes.byref(allowed), ctypes.byref(system)):
        raise ctypes.WinError(ctypes.get_last_error())
    if not kernel.SetProcessAffinityMask(process, ctypes.c_size_t(allowed.value & -allowed.value)):
        raise ctypes.WinError(ctypes.get_last_error())
    # QUOTA_LIMITS_HARDWS_MAX_ENABLE, the documented maximum resident set.
    if not kernel.SetProcessWorkingSetSizeEx(process, ctypes.c_size_t(1024 * 1024),
                                             ctypes.c_size_t(mebibytes * 2**20), 4):
        raise ctypes.WinError(ctypes.get_last_error())
    print("Live trial", json.dumps(dict(cpu_limit=1, working_set_limit_mib=mebibytes)), flush=True)


def word_onsets(folder):
    if not folder:
        return None
    result = {}
    for name, track, expected in zip(("mic", "far"), TRACKS, KEYWORDS):
        timing = {}
        for line in (folder / f"{name}-timed.txt").read_text(encoding="ascii").splitlines():
            word, ms = line.rsplit(" ", 1)
            if word.lower() in expected:
                timing[word.lower()] = float(ms) / 1000
        if set(timing) != expected:
            raise ValueError("The timed sentences must contain the target words")
        result[track] = timing
    return result


def available_windows_gib():
    import ctypes
    class Memory(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint32), ("load", ctypes.c_uint32),
                    ("total", ctypes.c_uint64), ("available", ctypes.c_uint64),
                    ("other", ctypes.c_uint64 * 5)]
    snapshot = Memory()
    snapshot.size = ctypes.sizeof(snapshot)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(snapshot)):
        raise ctypes.WinError()
    return round(snapshot.available / 2**30, 2)


def memory_usage():
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD),
                        ("peak", ctypes.c_size_t), ("current", ctypes.c_size_t),
                        ("other", ctypes.c_size_t * 4), ("commit", ctypes.c_size_t),
                        ("peak_commit", ctypes.c_size_t), ("private_commit", ctypes.c_size_t)]
        data = Counters()
        if not ctypes.windll.psapi.GetProcessMemoryInfo(ctypes.c_void_p(-1), ctypes.byref(data), ctypes.sizeof(data)):
            raise ctypes.WinError()
        return {label: round(value / 2**20, 1) for label, value in (
            ("peak_mib", data.peak), ("resident_mib", data.current), ("private_commit_mib", data.private_commit),
            ("peak_commit_mib", data.peak_commit))}
    import resource
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return {"peak_mib": round(peak / (2**20 if sys.platform == "darwin" else 1024), 1)}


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


def prepare(root, inputs, repeats, rate, alternating, second_system=None):
    rows = []
    for sec in range(repeats * 10):
        events = []
        for i, track in enumerate(TRACKS):
            path = root / f"{track}-{sec}.wav"
            offset = (sec % 10) * 2 * rate
            voice = second_system if second_system is not None and i == 1 and (sec // 10) % 2 else inputs[i]
            raw = voice[offset:offset + 2 * rate]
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


class PaceTrace:
    """Timing of synthetic packets only. No recording, transcript or process names."""

    def __init__(self):
        if os.name == "nt":
            print("Free GiB", available_windows_gib(), flush=True)
        self.previous = self.snapshot()
        self.sent = []
        self.count = 0

    @staticmethod
    def snapshot():
        clocks = {"wall": time.perf_counter(), "process": time.process_time()}
        if os.name == 'nt':
            import ctypes
            kernel = ctypes.windll.kernel32
            awake = ctypes.c_uint64()
            cpu = [ctypes.c_uint64() for _ in range(3)]
            if kernel.QueryUnbiasedInterruptTime(ctypes.byref(awake)):
                clocks["awake"] = awake.value / 10**7
            if kernel.GetSystemTimes(*(ctypes.byref(value) for value in cpu)):
                clocks["idle"] = cpu[0].value
                clocks["total"] = cpu[1].value + cpu[2].value
        return clocks

    def packet(self, wall, sent, progress):
        self.sent.append(max(0, wall - sent))
        if sent % 60:
            return
        current = self.snapshot()
        change = {k: current[k] - v for k, v in self.previous.items() if k in current}
        self.previous = current
        latest = progress[self.count:]
        self.count = len(progress)
        values = [p[1] for p in latest]
        delta = max(.001, change["wall"])
        info = dict(minute=sent // 60, observed=len(values), packet_lag_p95=percentile(values, .95),
                    packet_lag_max=percentile(values, 1), worker_cpu_s=round(change["process"], 2),
                    sent_late_max=round(max(self.sent[-60:]), 3),
                    latest_audio_s=progress[-1][0] if progress else 0, wall_s=round(delta, 2))
        if "awake" in change:
            info["suspended_s"] = round(max(0, delta - change["awake"]), 2)
        if change.get("total", 0) > 0:
            info["system_cpu_pct"] = round(100 * (1 - change["idle"] / change["total"]), 1)
        if os.name == "nt":
            sample = {**memory_usage(), "available_gib": available_windows_gib()}
            print("Speech memory", sent // 60, json.dumps(sample), flush=True)
        print("Pace trace", json.dumps(info), flush=True)

    @staticmethod
    def final(words, duration):
        for minute in range(math.ceil(duration / 60)):
            values = [v for (n, _, _), v in words.items() if n >= 1 and n // 6 == minute]
            if values:
                print("Word trace", json.dumps(dict(
                    minute=minute + 1, count=len(values), median=percentile(values, .5),
                    p95=percentile(values, .95), worst=percentile(values, 1),
                    over_4s=sum(t > 4 for t in values))), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--lab", type=Path, help="Override the worker source only for local development")
    parser.add_argument("--microphone", type=Path, required=True)
    parser.add_argument("--system", type=Path, required=True)
    parser.add_argument("--second-system", type=Path, help="Second remote voice saying the same words every other turn")
    parser.add_argument("--windows-budget", type=int, help="Use a single logical processor and this RAM limit in MiB")
    parser.add_argument("--marks", type=Path, help="Word-start files from synthetic Windows voices")
    parser.add_argument("--callhome", type=Path, help="Run the optional shipped speaker estimates alongside ASR")
    parser.add_argument("--english", type=Path, help="Optional verified preview English model")
    parser.add_argument("--repeats", type=int, default=6)
    parser.add_argument("--source-rate", type=int, default=48000)
    parser.add_argument("--pace", action="store_true")
    parser.add_argument("--alternating", action="store_true")
    parser.add_argument("--mode", default="english")
    parser.add_argument("--require-live", action="store_true")
    parser.add_argument("--trace", action="store_true", help="Print per-minute timing counters in a paced test")
    args = parser.parse_args()
    if args.trace and not args.pace:
        parser.error("--trace needs a paced call")
    if args.marks and (not args.pace or args.alternating):
        parser.error("Word timings require a paced overlapping call")
    if args.second_system and (args.marks or args.alternating or not args.callhome):
        parser.error("A second remote voice requires the speaker model and both tracks without word timings")
    if args.windows_budget:
        limit_this_worker(args.windows_budget)
    onsets = word_onsets(args.marks)
    word_delays = {}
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
        # The compatibility probe explicitly requests the old streaming
        # route. New Hinglish meetings on a full installation use Trelis.
        profile = "nemotron-live" if args.mode == "hinglish" else "nemotron-20"
        write_json(job / "request.json", {"job_id": "demo", "session_dir": str(session),
                   "profile": profile, "workflow_role": "live-final", "language_mode": args.mode})
        other = samples(args.second_system, args.source_rate) if args.second_system else None
        events = prepare(session, inputs, args.repeats, args.source_rate, args.alternating, other)
        duration = len(events)
        timeline = session / "timeline.jsonl"
        timeline.touch()
        first = {}
        first_speaker = {}
        first_saved_speaker = {}
        progress = []
        stop = threading.Event()
        failures = []
        published = 0

        def mark_words(rows, now):
            if not onsets:
                return
            for row in rows:
                # Each generated sentence starts on a 10 s boundary. Do not
                # reassign words across a boundary when a phrase closes late.
                window = int((row["end_seconds"] - .00001) // 10)
                track = row["source_track"]
                available = set(re.findall("[a-z]+", row["text"].lower()))
                for word, offset in onsets[track].items():
                    spoken = window * 10 + offset
                    if word in available and row["start_seconds"] <= spoken <= row["end_seconds"]:
                        word_delays.setdefault((window, track, word), now - spoken)

        def observe():
            nonlocal published
            path = job / "live-progress.json"
            last = last_saved = None
            saved_path = job / "status.json"
            revision = None
            try:
                with timeline.open("a", encoding="utf-8") as out:
                    while not stop.is_set():
                        elapsed = time.perf_counter() - start
                        while published < duration and elapsed >= published + 1:
                            out.write(events[published])
                            out.flush()
                            published += 1
                            if trace is not None:
                                trace.packet(elapsed, published, progress)
                        try:
                            stamp = path.stat().st_mtime_ns
                            if stamp != last:
                                state = read_json(path)
                                last = stamp
                                now = time.perf_counter() - start
                                for row in state["live_partials"]:
                                    if row["text"].strip():
                                        first.setdefault(row["source_track"], round(now, 3))
                                        if row.get("live_speakers", {}).get("slots"):
                                            first_speaker.setdefault(row["source_track"], round(now, 3))
                                mark_words(state["live_partials"], now)
                                if onsets and state["segments_revision"] != revision:
                                    saved = read_json(job / "status.json")
                                    revision = saved["segments_revision"]
                                    mark_words(saved["segments"][-4:], time.perf_counter() - start)
                                seconds = state["processed_audio_seconds"]
                                if seconds > 0:
                                    progress.append((seconds, max(0, now - seconds)))
                        except (FileNotFoundError, PermissionError):
                            pass
                        if args.second_system:
                            # A completed phrase may have a number before any
                            # provisional row. Poll both files independently.
                            try:
                                stamp = saved_path.stat().st_mtime_ns
                                if stamp != last_saved:
                                    snapshot = read_json(saved_path)
                                    last_saved = stamp
                                    observed = time.perf_counter() - start
                                    for row in snapshot.get("segments", []):
                                        if row.get("text") and row.get("live_speakers", {}).get("slots"):
                                            first_saved_speaker.setdefault(row["source_track"], round(observed, 3))
                            except (FileNotFoundError, PermissionError):
                                pass
                        stop.wait(.04)
            except Exception as exc:
                failures.append(exc)
                (job / "stop.request").touch()

        if not args.pace:
            timeline.write_text("".join(events), encoding="utf-8")
        trace = PaceTrace() if args.trace else None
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
                       model_load_s=round(load, 3), keywords=hits, **memory_usage(),
                       engine=result["segments"][0]["model_id"], version=result["segments_revision"])
        if args.callhome:
            remote = [s for s in result["segments"] if s["source_track"] == "system" and s["text"]]
            labels = [s.get("live_speakers", {}).get("slots", []) for s in remote]
            metrics.update(speaker_estimates=result.get("live_speaker_error") or "available",
                           remote_segments=len(remote), numbered_segments=sum(bool(slots) for slots in labels),
                           speaker_numbers=sorted({slot for slots in labels for slot in slots}))
            if args.pace:
                metrics["first_live_label_s"] = first_speaker.get("system")
                if args.second_system:
                    metrics["first_saved_label_s"] = first_saved_speaker.get("system")
                    observed_labels = [v for v in (first_speaker.get("system"), first_saved_speaker.get("system"))
                                       if v is not None and v < duration]
                    metrics["first_number_during_call_s"] = min(observed_labels, default=None)
                if "microphone" in first_speaker or "microphone" in first_saved_speaker:
                    raise RuntimeError("A remote speaker number was attached to the microphone")
            if args.second_system:
                # Use the most active speaker in each source turn. Segment
                # boundaries need not match the 10-second voice changes.
                by_turn = [{} for _ in range(args.repeats)]
                for seg in remote:
                    for turn in seg.get("live_speakers", {}).get("turns", []):
                        for tick in range(round(turn["start"]*10), round(turn["end"]*10)):
                            totals = by_turn[tick // 100]
                            for slot in turn["slots"]:
                                totals[slot] = totals.get(slot, 0) + 1
                metrics["remote_sequence"] = [max(t, key=t.get) if t else None for t in by_turn]
        if args.pace:
            metrics.update(first_partial_s=first, lag_after_10s_p50=percentile(lag, .5),
                           lag_after_10s_p95=percentile(lag, .95), lag_final_10s_p95=percentile(last, .95),
                           finish_s=round(wall-duration, 3), observations=len(progress))
        else:
            metrics.update(warm_fraction=round((wall - load) / duration, 3))
        if args.pace and onsets:
            mark_words(result["segments"][-4:], wall)
            observed = [delay for (index, _, _), delay in word_delays.items() if index >= 1]
            metrics.update(measured_word_count=len(observed), possible_words=(args.repeats-1)*10,
                           word_start_to_worker_p50=percentile(observed, .5),
                           word_start_to_worker_p95=percentile(observed, .95))
        if trace is not None and onsets:
            trace.final(word_delays, duration)
        print("Live result", json.dumps(metrics), flush=True)
        if any(hit < 3 * (args.repeats if not args.alternating else (args.repeats + 1 - i)//2)
               for i, hit in enumerate(hits)):
            raise RuntimeError("Too few keywords for a live call")
        if args.require_live:
            if args.callhome:
                if result.get("live_speaker_error"):
                    raise RuntimeError(f"Numbered {metrics['numbered_segments']} of {metrics['remote_segments']} "
                                       f"remote segments. {result['live_speaker_error']}")
                if not metrics["numbered_segments"]:
                    raise RuntimeError("The saved transcript contains no numbered remote segments")
                if args.second_system and args.pace and metrics["first_number_during_call_s"] is None:
                    raise RuntimeError("Remote voices were numbered only after the recording ended")
            if args.mode == "english" and metrics["engine"] != "zipformer":
                raise RuntimeError("Expected the fast English preview engine")
            if args.pace:
                if onsets and (len(observed) < .7 * metrics["possible_words"]
                               or metrics["word_start_to_worker_p95"] > 4):
                    raise RuntimeError("Too few words arrived promptly on the two speech streams")
                if (len(first) != 2 or not last or statistics.median(last) > 2
                        or not lag or percentile(lag, .95) > 3 or wall > duration + 4):
                    raise RuntimeError("Excessive delay in paced live transcription")
            elif wall - load >= duration:
                raise RuntimeError("Cannot keep up with both channels")


if __name__ == "__main__":
    main()
