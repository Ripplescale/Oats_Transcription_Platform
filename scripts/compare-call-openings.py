"""Measure the first minute of speech both immediately and after 10 seconds of silence.

This separate test uses the unchanged downloaded worker, with an open desktop
and the same spreadsheet and slide loads as the recording check. Synthetic
journal input and worker output only. No device capture or UI latency claims.
"""
from __future__ import annotations

from collections import Counter
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import time
import wave

TOOLS = Path(__file__).resolve().parent
HELPERS = TOOLS / "recorder-check"
RATE = 48000
ROUNDS = 6
TRACKS = ("microphone", "system")


def packets(session, voices, quiet):
    events = []
    for sec in range(quiet + ROUNDS * 10):
        rows = []
        for track, voice in zip(TRACKS, voices):
            offset = ((sec - quiet) % 10) * 2 * RATE
            block = bytes(2 * RATE) if sec < quiet else voice[offset:offset + 2 * RATE]
            assert len(block) == 2 * RATE
            path = session / f"{track}-{sec}.wav"
            assert not path.exists()
            with wave.open(str(path), "wb") as sound:
                sound.setparams((1, 2, RATE, 0, "NONE", ""))
                sound.writeframes(block)
            rows.append(dict(kind="audio_chunk", track=track, sequence=sec, file=path.name,
                             start_seconds=sec, end_seconds=sec+1, sample_count=RATE,
                             sample_rate=RATE, sha256=hashlib.sha256(path.read_bytes()).hexdigest()))
        events.append("".join(json.dumps(row) + "\n" for row in rows))
    events[-1] += json.dumps(dict(kind="capture_stopped", at_seconds=len(events))) + "\n"
    events[-1] += json.dumps(dict(kind="capture_finalized")) + "\n"
    return events


def words(rows):
    return {name: Counter(word for row in rows if row["source_track"] == name
                          for word in re.findall("[a-z]+", row["text"].lower())) for name in TRACKS}


def score(views, markers, quiet, percentile, start_round=0):
    # A first or confirming word on the correct track, before the next repeat.
    delays = []
    for m in markers:
        for number in range(start_round, ROUNDS):
            onset = quiet + 10 * number + m["start"]
            for at, counts in views:
                values = counts[m["track"]]
                if onset <= at < onset + 10 and max(values[m["word"]], values[m["confirm"]]) > number:
                    delays.append(at - onset)
                    break
    return dict(found=len(delays), expected=(ROUNDS-start_round) * len(markers), p50_s=percentile(delays, .5),
                p95_s=percentile(delays, .95), worst_s=percentile(delays, 1),
                over_four=sum(value > 4 for value in delays))


def measure(setup, bench, base, job, runtime, config, timeline, blocks, markers, quiet):
    python = config["models"]["nemotron"].get("python_executable") or config["python_executable"]
    command = [python, "-B", config["worker_script"], "--config", runtime, "--request", job / "request.json"]
    env = {**os.environ, "STTAPP_PARENT_PID": str(os.getpid()), "DO_NOT_TRACK": "1",
           "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1"}
    saved = job / "status.json"
    live = job / "live-progress.json"
    first, samples, views = {}, [], []
    published = 0
    speaker = ready = None
    interval = 0
    duration = len(blocks)
    start = time.monotonic()
    with setup["started"](command, cwd=base, env=env, stdin=subprocess.DEVNULL) as worker:
        with timeline.open("a", encoding="utf-8") as out:
            while worker.poll() is None:
                at = time.monotonic() - start
                assert at < duration + 45, "Worker failed to finish"
                while published < duration and published + 1 <= at:
                    out.write(blocks[published])
                    out.flush()
                    published += 1
                if at >= interval + 5 and at < duration - 1:
                    samples.append(setup["resident"](worker))
                    interval += 5
                try:
                    status = setup["read"](saved)
                    if ready is None and status.get("model_startup"):
                        ready = round(time.monotonic() - start, 3)
                    rows = status["segments"].copy()
                    if status["state"] == "running":
                        progress = setup["read"](live)
                        if (progress["stream_id"] == status.get("stream_id") and
                                progress["segments_revision"] == status["segments_revision"]):
                            rows += progress["live_partials"]
                    observe(rows, time.monotonic() - start, first, views)
                    if speaker is None and any(r["source_track"] == "system" and r["text"].strip()
                                               and r.get("live_speakers", {}).get("slots") for r in rows):
                        speaker = round(time.monotonic() - start - quiet, 3)
                except (FileNotFoundError, PermissionError):
                    pass
                time.sleep(.10)
        finish = round(time.monotonic() - start - duration, 3)
        assert worker.returncode == 0
    result = setup["read"](saved)
    assert result["state"] == "complete" and result["live_engine"] == "zipformer"
    assert not result.get("live_speaker_error")
    assert published == duration and len(views) > 10
    for name in TRACKS:
        track = [r for r in result["segments"] if r["source_track"] == name]
        assert track and abs(track[0]["start_seconds"]) < 1e-6
        assert abs(track[-1]["end_seconds"] - duration) < 1e-6
        assert all(abs(a["end_seconds"] - b["start_seconds"]) < 1e-6 for a, b in zip(track, track[1:]))
    observe(result["segments"], duration + finish, first, views)
    targets = score(views, markers, quiet, bench["percentile"])
    totals = views[-1][1]
    hits = sum(min(ROUNDS, totals[m["track"]][m["word"]]) for m in markers)
    # The Windows voice can produce homophones. Count exact words separately
    # from the same confirmation words used in the panel and audio checks.
    exact = {m["word"]: totals[m["track"]][m["word"]] for m in markers}
    confirmed = sum(min(ROUNDS, max(exact[m["word"]], totals[m["track"]][m["confirm"]])) for m in markers)
    sample = {name: " ".join(row["text"] for row in result["segments"]
                              if row["source_track"] == name and row["start_seconds"] < quiet + 10)
              for name in TRACKS}
    first_both = max(first.values()) if len(first) == 2 else None
    report = dict(quiet_s=quiet, both_from_start_s=first_both,
                  both_from_speech_s=round(first_both - quiet - .58, 3) if first_both else None,
                  ready_s=ready, first_number_after_quiet_s=speaker, finish_s=finish,
                  max_sampled_mib=max(samples), speech_s=ROUNDS * 10, first_hits=hits,
                  exact_words=exact, all_first_words_correct=hits == targets["expected"],
                  confirmed_final=confirmed, first_example=sample,
                  after_20s=score(views, markers, quiet, bench["percentile"], start_round=2),
                  timing=targets, words_in_silence=any(at < quiet and any(counts.values()) for at, counts in views))
    print("Call opening", json.dumps(report), flush=True)
    return report


def observe(rows, at, first, views):
    counts = words(rows)
    for name in TRACKS:
        if counts[name]:
            first.setdefault(name, round(at, 3))
    views.append((at, counts))


def compare(reports):
    # Check consistent first-word scores across conditions on one machine.
    # Keep exact misses visible. A later confirmation is not an exact match.
    assert reports
    reference = reports[0]["exact_words"]
    # Require no regression relative to the independently recorded exact
    # counts on this same verified package in the hour-long panel test.
    # The Windows synthetic voice produced 1,800/2,160 exact first words.
    # Continue reporting whether the full 36/36 spelling test passed.
    baseline = 1800 if os.name == "nt" else 2160
    for r in reports:
        assert r["confirmed_final"] == r["timing"]["expected"] == 36
        assert r["first_number_after_quiet_s"] is not None and not r["words_in_silence"]
        assert r["exact_words"] == reference, (r["exact_words"], reference)
        assert r["first_hits"] == sum(reference.values()) and len(reference) == 6
        assert r["first_hits"] * 2160 >= r["timing"]["expected"] * baseline
    print("Exact first words", json.dumps(dict(words=reference, expected=36,
          all_correct=all(r["all_first_words_correct"] for r in reports))), flush=True)


def main():
    if os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise SystemExit("Use the disposable preview verification hosts")
    setup = runpy.run_path(str(HELPERS / "run.py"))
    bench = runpy.run_path(str(TOOLS / "qualify-live-call.py"))
    docs = runpy.run_path(str(HELPERS / "multitasking.py"))
    base = Path(os.environ["RUNNER_TEMP"]).resolve() / "oats-recording-test"
    root, assets, _ = setup["prepare_windows" if os.name == "nt" else "prepare_mac"](base)
    config = setup["read"](root / "runtime.json")
    assert config["network_inference"] is False and config.get("preview_english_path")
    config["callhome_model"] = str(assets / "resources/callhome/ls_eend_callhome_step.onnx")
    runtime = base / "comparison.json"
    setup["write"](runtime, config)
    assert setup["RATE"] == RATE and setup["TRACKS"] == TRACKS
    raw = setup["marked_audio"](base, bench)
    markers = setup["read"](base / "markers.json")
    assert len(markers) == 6 and min(m["start"] for m in markers) == .58
    env = {**os.environ, "OMP_NUM_THREADS": "1", "MKL_NUM_THREADS": "1",
           "VECLIB_MAXIMUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1"}
    order = (0, 10, 10, 0) if os.environ["FIRST_TRIAL"] == "direct" else (10, 0, 0, 10)
    reports = []
    with ExitStack() as stack:
        desktop = docs["open_window"](stack, setup, root, assets, base)
        for num, quiet in enumerate(order):
            job = base / f"start-{num}"
            job.mkdir()
            session = job / "call"
            session.mkdir()
            setup["write"](session / "session.json", dict(session_id="synthetic"))
            timeline = session / "timeline.jsonl"
            timeline.touch()
            setup["write"](job / "request.json", dict(job_id=f"start-{num}", session_dir=str(session),
                            profile="nemotron-20", workflow_role="live-final", language_mode="english"))
            blocks = packets(session, raw, quiet)
            with ExitStack() as work:
                tasks = [work.enter_context(setup["started"](
                    [config["python_executable"], "-I", "-B", HELPERS / "multitasking.py", kind],
                    cwd=job, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env
                )) for kind in ("sheet", "slides")]
                for child in tasks:
                    assert child.stdout.readline().startswith("ready ")
                for child in tasks:
                    child.stdin.write("start\n")
                    child.stdin.flush()
                reports.append(measure(setup, bench, base, job, runtime, config, timeline, blocks, markers, quiet))
                assert all(task.poll() is None for task in (*tasks, desktop))
    assert len(reports) == 4
    compare(reports)


if __name__ == "__main__":
    main()
