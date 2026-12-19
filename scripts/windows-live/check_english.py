"""Exercise actual first launch, isolated per-job Python and one warm reopen in CI."""
from __future__ import annotations

from contextlib import closing, contextmanager
import json
import os
import re
from pathlib import Path
import runpy
import shutil
import sqlite3
import subprocess
import time

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent
APP = SCRIPTS.parent / "windows-preview/Oats English Preview.exe"
SPEAKERS = APP.parent / "resources/callhome/ls_eend_callhome_step.onnx"


def read(path: Path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write(path: Path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


@contextmanager
def child(command, **options):
    process = subprocess.Popen(command, **options)
    try:
        yield process
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=15)


@contextmanager
def open_preview(root: Path, scratch: Path, first: bool):
    trap = scratch / "not-the-preview"
    assert not trap.exists()
    start = time.monotonic()
    database = root / "meeting_minutes.sqlite"
    environment = {**os.environ, "STTAPP_DATA_DIR": str(trap)}
    with child([str(APP)], cwd=APP.parent, env=environment) as ui:
        while time.monotonic() - start < 150:
            if ui.poll() is not None or trap.exists():
                raise RuntimeError("The English preview closed or used inherited app data")
            if database.exists():
                try:
                    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                        rows = db.execute("SELECT success FROM _sqlx_migrations").fetchall()
                    if rows and all(row[0] for row in rows):
                        break
                except sqlite3.OperationalError:
                    pass
            time.sleep(0.25)
        else:
            raise RuntimeError("No successful first launch in a clean Windows profile")
        assert (root / "preview-version").read_text().strip() == os.environ["GITHUB_SHA"]
        print("Preview opened and applied", len(rows), "migrations to its own database.",
              "first" if first else "again", round(time.monotonic() - start, 2), "s", flush=True)
        # The embedded browser must also exist. This samples no window titles.
        time.sleep(7)
        cmd = ("& ./scripts/measure-windows-memory.ps1 -AppId " + str(ui.pid)
               + " -RequireWebView | ConvertTo-Json -Compress")
        summary = json.loads(subprocess.check_output(["pwsh", "-NoProfile", "-NonInteractive", "-Command", cmd]))
        print("English preview desktop", json.dumps(summary), flush=True)
        yield ui
        assert not trap.exists() and ui.poll() is None


def test_worker(root: Path, scratch: Path, audio: Path, ui) -> None:
    """Use the same entry point bytes and arguments as a real recording job."""
    config = read(root / "runtime.json")
    assert config["network_inference"] is False and config["summaries_enabled"] is False
    assert config["models"]["nemotron"]["languages"] == {}
    for path in (config["python_executable"], config["worker_script"], config["registry_path"],
                 config["speech_gate"]["model_path"], config["preview_english_path"]):
        assert Path(path).is_absolute() and Path(path).resolve(strict=True).is_relative_to(root)
    capture, job = scratch / "case with spaces", scratch / "recording job"
    capture.mkdir()
    job.mkdir()
    source = job / "worker-source-test"
    worker = Path(config["worker_script"])
    assert worker.read_bytes() == (Path(os.environ["RUNNER_TEMP"]) / "job-worker.py").read_bytes()
    shutil.copytree(worker.parent, source)
    config.update(worker_script=str(source / "worker.py"), registry_path=str(source / "models.json"),
                  callhome_model=str(SPEAKERS))
    snapshot = job / "runtime-snapshot.json"
    write(snapshot, config)
    write(capture / "session.json", {"session_id": "synthetic"})
    request = job / "request.json"
    write(request, {"job_id": "demo", "session_dir": str(capture), "profile": "nemotron-20",
                    "workflow_role": "live-final", "language_mode": "english"})
    bench = runpy.run_path(str(SCRIPTS / "qualify-live-call.py"))
    inputs = [bench["samples"](audio / name, 48000) for name in ("mic-timed.wav", "far-timed.wav")]
    events = bench["prepare"](capture, inputs, 3, 48000, False)
    timeline = capture / "timeline.jsonl"
    timeline.touch()
    words = {}
    start = time.monotonic()
    command = [config["python_executable"], "-B", config["worker_script"],
               "--config", str(snapshot), "--request", str(request)]
    with child(command, cwd=scratch) as worker_process:
        for n, event in enumerate(events, 1):
            time.sleep(max(0, start + n - time.monotonic()))
            if worker_process.poll() is not None:
                raise RuntimeError("The isolated worker exited before capture completed")
            with timeline.open("a", encoding="utf-8") as f:
                f.write(event)
            progress = job / "live-progress.json"
            if progress.is_file():
                for row in read(progress).get("live_partials", []):
                    if row["text"].strip():
                        words.setdefault(row["source_track"], n)
            if n == 12:
                # Two independent trees on the same runner. The window is
                # open but the fixture sends packets directly to the worker.
                cmd = ("$a = & ./scripts/measure-windows-memory.ps1 -AppId " + str(ui.pid)
                       + " -RequireWebView; $w = & ./scripts/measure-windows-memory.ps1 -AppId "
                       + str(worker_process.pid)
                       + "; @($a.private_resident_mib,$w.private_resident_mib) | ConvertTo-Json -Compress")
                sizes = json.loads(subprocess.check_output(["pwsh", "-NoProfile", "-NonInteractive", "-Command", cmd]))
                assert len(sizes) == 2 and all(x > 0 for x in sizes)
                print("Concurrent private MiB", json.dumps(dict(window=sizes[0], worker=sizes[1])), flush=True)
        outcome = worker_process.wait(timeout=15)
    lag = time.monotonic() - start - len(events)
    result = read(job / "status.json")
    if outcome or result["state"] != "complete":
        raise RuntimeError(result.get("error") or "Incomplete generated meeting")
    assert set(words) == {"microphone", "system"} and max(words.values()) < len(events)
    assert not result.get("live_speaker_error")
    assert result["live_engine"] == "zipformer"
    for track, targets in zip(bench["TRACKS"], bench["KEYWORDS"]):
        rows = [s for s in result["segments"] if s["source_track"] == track]
        assert rows and rows[-1]["end_seconds"] == len(events)
        assert all(s["model_id"] == "zipformer" for s in rows)
        text = " ".join(row["text"] for row in rows).lower()
        if len(targets.intersection(re.findall("[a-z]+", text))) < 3:
            raise RuntimeError(f"The independent {track} worker missed its own test sentence")
        labelled = any(s.get("live_speakers", {}).get("slots") for s in rows)
        assert labelled == (track == "system")
    print("Independent worker", json.dumps(dict(first_observed_s=words, duration=len(events),
                                                 finish_s=round(lag, 3))), flush=True)
    if lag > 5:
        raise RuntimeError("The fresh Windows worker did not keep up with the generated call")


def main():
    if os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise SystemExit("Use a disposable GitHub Windows runner")
    local = Path(os.environ["LOCALAPPDATA"]).resolve()
    scratch = Path(os.environ["RUNNER_TEMP"]) / "english-smoke"
    scratch.mkdir()
    root = local / "OatsEnglishPreview" / os.environ["GITHUB_SHA"][:12]
    assert not root.exists() and not (local / "STTApp/runtime.json").exists()
    assert not (local / 'OatsLivePreview' / os.environ['GITHUB_SHA'][:12]).exists()
    with open_preview(root, scratch, True) as ui:
        origin = (root / "runtime.json").read_bytes()
        marker = root / "check-reopen.txt"
        marker.write_text("workspace check", encoding="utf-8")
        probe = subprocess.run(
            ["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-File",
             str(SCRIPTS / "test-live-windows.ps1"), "-Config", str(root / "runtime.json"),
             "-Callhome", str(SPEAKERS), "-Repeats", "6"], stdout=subprocess.PIPE, text=True)
        print(probe.stdout, flush=True)
        probe.check_returncode()
        prefix = "Synthetic WAV and word timings in "
        audio = Path(next(line[len(prefix):] for line in probe.stdout.splitlines() if line.startswith(prefix)))
        test_worker(root, scratch, audio, ui)
        # Some devices deliver 44.1 kHz. Exercise the shipped resampler in a
        # fresh process with the same marked input and the normal desktop policy.
        python = read(root / "runtime.json")["python_executable"]
        subprocess.run([python, "-I", "-B", SCRIPTS / "qualify-live-call.py",
                        "--config", root / "runtime.json", "--microphone", audio / "mic-timed.wav",
                        "--system", audio / "far-timed.wav", "--marks", audio, "--callhome", SPEAKERS,
                        "--source-rate", "44100", "--repeats", "6", "--pace", "--require-live"],
                       check=True, timeout=180, cwd=scratch, creationflags=subprocess.NORMAL_PRIORITY_CLASS,
                       env={**os.environ, "STTAPP_PARENT_PID": str(ui.pid)})
    time.sleep(2)
    with open_preview(root, scratch, False):
        assert marker.read_text(encoding="utf-8") == "workspace check"
        assert (root / "runtime.json").read_bytes() == origin
        assert not (local / "STTApp/runtime.json").exists()
        assert not (local / "OatsLivePreview" / os.environ["GITHUB_SHA"][:12]).exists()
        print("Isolated English workspace survived reopen", flush=True)


if __name__ == "__main__":
    main()
