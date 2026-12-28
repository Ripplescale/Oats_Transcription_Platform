"""Pace overlapping public Hindi/English → Tamil → Hindi/English through the installed Live Auto worker.

Run prepare.py live-auto first. Both tracks use read speech. This exercises the
installed detector and decoder and the checkout's native observation policy at
five-second intervals. No microphone, audio device, UI or natural meeting is used.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import wave

TRACKS = ("microphone", "system")
RATE = 16000
DURATION = 100

# Keep the native vote thresholds, onset and return rules in one place.
# The ordinary five-second poll skips the desktop's optional early probes.
DRIVER = r"""
mod observation;
use std::{io::{self, BufRead}, path::PathBuf};
use serde_json::{json, Value};

fn main() -> Result<(), String> {
    let session = PathBuf::from(std::env::args_os().nth(1).unwrap());
    let id = session.file_name().unwrap().to_str().unwrap();
    let mut state = observation::Observation::default();
    for line in io::stdin().lock().lines() {
        let msg: Value = serde_json::from_str(&line.unwrap()).unwrap();
        if let Some(raw) = msg.get("raw") {
            state.observe_live(raw, msg["available"].as_f64().unwrap(), |lang| lang == "ta")?;
        }
        state.complete = msg["complete"] == true;
        observation::save(&session, id, &state)?;
        println!("{}", json!({"cursor_seconds":state.cursor_seconds,
                              "return_floor":state.return_floor(),"switches":state.status("monitoring")["switches"]}));
    }
    Ok(())
}
"""


def build_observer(work):
    tauri = Path(__file__).resolve().parents[2] / "frontend" / "src-tauri"
    for name in ("Cargo.toml", "Cargo.lock"):
        shutil.copyfile(tauri / "capture-core-tests" / name, work / name)
    src = work / "src"
    src.mkdir()
    shutil.copyfile(tauri / "src/local_transcription/language_detection/observation.rs", src / "observation.rs")
    (src / "main.rs").write_text(DRIVER, encoding="utf-8")
    target = work / "target"
    subprocess.run(["cargo", "build", "--quiet", "--locked", "--target-dir", target],
                   cwd=work, check=True, timeout=300)
    return target / "debug" / ("stt-capture-core-tests.exe" if os.name == "nt" else "stt-capture-core-tests")


def packets(session):
    fixtures = Path(os.environ["RUNNER_TEMP"]) / "trelis-probe"
    pcm = {t: (fixtures / f"live-auto-{t}.pcm").read_bytes() for t in TRACKS}
    if any(len(data) != 2 * RATE * DURATION for data in pcm.values()):
        raise ValueError("Incomplete public speech fixture")
    rows = []
    for sec in range(DURATION):
        events = []
        for track in TRACKS:
            path = session / f"{track}-{sec}.wav"
            with wave.open(str(path), "wb") as audio:
                audio.setparams((1, 2, RATE, 0, "NONE", ""))
                audio.writeframes(pcm[track][sec * 2 * RATE:(sec + 1) * 2 * RATE])
            events.append(dict(kind="audio_chunk", track=track, file=path.name, sequence=sec,
                               start_seconds=sec, end_seconds=sec + 1, sample_count=RATE,
                               sample_rate=RATE, sha256=hashlib.sha256(path.read_bytes()).hexdigest()))
        rows.append("".join(json.dumps(e) + "\n" for e in events))
    return rows


def send(proc, payload):
    proc.stdin.write(json.dumps(payload) + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline()
    if not line:
        raise RuntimeError(f"Probe process exited unexpectedly ({proc.poll()})")
    return json.loads(line)


def probe(detector, observer, session, state, sec):
    started = time.monotonic()
    raw = send(detector, dict(id=str(sec), session=str(session),
                              cursor_seconds=state["cursor_seconds"], return_floor=state["return_floor"]))
    if raw["id"] != str(sec) or raw.get("reason") not in (
            None, "insufficient_speech", "conflicting_languages", "low_confidence"):
        raise RuntimeError(f"Detector error: {raw}")
    available = max(sec, raw["next_cursor_seconds"])
    state = send(observer, dict(raw=raw, available=available, complete=sec == DURATION))
    print("AUTO_VOTE", json.dumps(dict(audio_s=sec, vote=raw, switches=state["switches"],
                                       elapsed_s=round(time.monotonic() - started, 3))), flush=True)
    return state


def visible(rows, end):
    # Require real text from both routes. Old Trelis text cannot count as the return.
    result = set()
    for row in rows:
        if not row["text"].strip() or row["end_seconds"] > end:
            continue
        if row["model_id"] == "indicconformer" and row.get("language_mode") == "ta":
            if any("\u0b80" <= c <= "\u0bff" for c in row["text"]):
                result.add((row["source_track"], "ta"))
        elif row["model_id"] == "trelis":
            if row["end_seconds"] <= 20:
                result.add((row["source_track"], "initial"))
            if row["start_seconds"] >= 60:
                result.add((row["source_track"], "return"))
    return result


def validate(report, live_times):
    if report["state"] != "complete" or report.get("live_auto_error"):
        raise RuntimeError(report.get("error") or report.get("live_auto_error") or report["state"])
    switches = report["applied_switches"]
    if [s["language"] for s in switches] != ["ta", "hinglish"] or not (
            20 <= switches[0]["confirmed_at_seconds"] < 60 <= switches[1]["confirmed_at_seconds"] < DURATION):
        raise RuntimeError(f"Unexpected switch sequence: {switches}")
    final = visible(report["segments"], DURATION)
    for track in TRACKS:
        for phase, deadline in (("initial", 60), ("ta", 60), ("return", DURATION)):
            if (track, phase) not in final or live_times[track].get(phase, deadline) >= deadline:
                raise RuntimeError(f"Missing live or retained {phase} text on {track}")
        cursor = 0
        for row in sorted((r for r in report["segments"] if r["source_track"] == track),
                          key=lambda r: r["start_seconds"]):
            if abs(row["start_seconds"] - cursor) > 1 / RATE or row["end_seconds"] <= cursor:
                raise RuntimeError(f"Coverage gap or overlap on {track} at {cursor}")
            cursor = row["end_seconds"]
        if cursor != DURATION or report["cursors"][track] != DURATION:
            raise RuntimeError(f"Truncated transcript on {track}")


def run(root, work):
    config = root / "runtime.json"
    options = json.loads(config.read_bytes())
    worker = Path(options["worker_script"]).resolve(strict=True)
    if not worker.is_relative_to(root) or options["network_inference"]:
        raise RuntimeError("Expected an installed offline runtime")
    model = options["models"]["trelis"]
    if not model.get("mac_live_ready") or "ta" not in options["models"]["indicconformer"]["languages"]:
        raise RuntimeError("Missing live Trelis or Tamil")
    observer_exe = build_observer(work)
    session, job = work / "public", work / "job"
    session.mkdir()
    job.mkdir()
    rows = packets(session)
    timeline = session / "timeline.jsonl"
    timeline.touch()
    (session / "session.json").write_text(json.dumps(dict(session_id=session.name)))
    request = job / "request.json"
    request.write_text(json.dumps(dict(job_id=job.name, profile="trelis-auto", language_mode="hinglish",
        session_dir=str(session), capture_session_id=session.name, workflow_role="live-final",
        live_auto=True, live_routes={"hinglish": "trelis-auto", "ta": "indicconformer-20"})))
    detector_script = worker.parent / "sttbench/recording_language.py"
    pipes = dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    live_times = {track: {} for track in TRACKS}
    backlog = []
    started = time.monotonic()
    python = options["python_executable"]
    with subprocess.Popen([observer_exe, session], **pipes) as observer, \
         subprocess.Popen([python, "-I", "-B", detector_script, "--config", config, "--serve"], **pipes) as detector:
        state = send(observer, {})
        if json.loads(detector.stdout.readline()) != {"state": "ready"}:
            raise RuntimeError("Detector setup failed")
        detector_ready = time.monotonic() - started
        start = time.monotonic()
        with subprocess.Popen([python, "-I", "-B", worker, "--config", config, "--request", request]) as proc, \
             ThreadPoolExecutor(max_workers=1) as pool:
            try:
                status = job / "status.json"
                pending = None
                with timeline.open("a", encoding="utf-8") as output:
                    for sec, packet in enumerate(rows, 1):
                        while time.monotonic() - start < sec:
                            if proc.poll() is not None:
                                raise RuntimeError(f"Worker exited before stop ({proc.returncode})")
                            if status.is_file():
                                report = json.loads(status.read_bytes())
                                for track, phase in visible(report.get("segments", []), sec - 1):
                                    live_times[track].setdefault(phase, round(time.monotonic() - start, 3))
                            time.sleep(.1)
                        lag = time.monotonic() - start - sec
                        if lag > 1:
                            raise RuntimeError(f"Pacing delayed by {lag:.2f}s")
                        if sec == DURATION:
                            packet += json.dumps(dict(kind="capture_stopped", at_seconds=sec)) + "\n"
                            packet += json.dumps(dict(kind="capture_finalized")) + "\n"
                        output.write(packet)
                        output.flush()
                        if sec % 5 == 0:
                            cursors = json.loads(status.read_bytes()).get("cursors", {}) if status.exists() else {}
                            backlog.append(round(sec - min(cursors.get(t, 0) for t in TRACKS), 3))
                            # A slow detector cannot pause the simulated recorder.
                            if pending is not None:
                                if not pending.done() and sec < DURATION:
                                    continue
                                state = pending.result()
                            pending = pool.submit(probe, detector, observer, session, state, sec)
                pending.result()
                code = proc.wait(timeout=90)
            finally:
                if proc.poll() is None:
                    proc.kill()
    report = json.loads(status.read_bytes())
    elapsed = time.monotonic() - start
    startup = report.get("model_startup", {}).get("timing", {})
    print("AUTO_RESULT", json.dumps(dict(backend=model["backend"], startup=startup, detector_ready_s=round(detector_ready, 3),
          duration_s=DURATION, elapsed_s=round(elapsed, 3), drain_s=round(elapsed - DURATION, 3),
          first_text_s=live_times, backlog_before_each_5s_commit_s=backlog, state=report["state"],
          switches=report.get("applied_switches", []), error=report.get("live_auto_error"),
          final_cursors=report["cursors"])), flush=True)
    if code:
        raise RuntimeError(report.get("error") or "Worker failed")
    validate(report, live_times)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        run(Path(sys.argv[1]).resolve(), Path(tmp).resolve())
