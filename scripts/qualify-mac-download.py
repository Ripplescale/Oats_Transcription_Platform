"""Test the downloaded DMG on a second, clean native runner using generated speech."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import platform
import plistlib
import sqlite3
import subprocess
import sys
import tempfile
import time


def run(*args):
    subprocess.run([str(a) for a in args], check=True)


def resident(pid):
    raw = subprocess.check_output(["ps", "-p", str(pid), "-o", "rss="])
    return round(int(raw.strip()) / 1024, 1)


def check(image: Path, base: Path):
    volume = base / "volume"
    volume.mkdir()
    app = base / "Applications copy" / "oats.app"
    app.parent.mkdir()
    run("hdiutil", "verify", image)
    run("hdiutil", "attach", image, "-readonly", "-nobrowse", "-mountpoint", volume)
    try:
        run("ditto", volume / "oats.app", app)
    finally:
        run("hdiutil", "detach", volume)
    run("codesign", "--verify", "--deep", "--strict", app)
    contents = app / "Contents"
    info = plistlib.loads((contents / "Info.plist").read_bytes())
    assert info.get("NSMicrophoneUsageDescription") and info.get("NSAudioCaptureUsageDescription")
    exe = contents / "MacOS" / info["CFBundleExecutable"]
    arch = platform.machine()
    run("lipo", exe, "-verify_arch", arch)
    run("lipo", contents / "MacOS/ffmpeg", "-verify_arch", arch)

    assets = contents / "Resources"
    payload = assets / "mac-setup"
    run("tar", "-xzf", payload / "python.tar.gz", "-C", base)
    root = base / "English workspace"
    run(base / "python/bin/python3", "-I", "-B", payload / "stt_lab/tools/setup_macos.py",
        "--data-root", root, "--english-only")
    runtime = root / "runtime.json"
    config = json.loads(runtime.read_text())
    quick = config["python_executable"]
    assert config["network_inference"] is False and config["preview_english_path"]
    assert "trelis" not in config["models"] and not config["models"]["nemotron"]["languages"]
    for name, rate, sentence in (
        ("mic", "145", "The meeting starts at nine on Monday. Please bring the sales report and the new budget. We need to check the numbers."),
        ("far", "159", "We can deliver the first order on Friday. Please confirm the price and the shipping address. We will update the customer."),
    ):
        sound = base / (name + ".aiff")
        run("say", "-r", rate, "-o", sound, sentence)
        run("afconvert", sound, base / (name + ".wav"), "-f", "WAVE", "-d", "LEI16@16000", "-c", "1")

    database = root / "meeting_minutes.sqlite"
    with closing(sqlite3.connect(database)) as db:
        db.execute("VACUUM")
    scripts = Path(__file__).resolve().parent
    env = {**os.environ, "STTAPP_DATA_DIR": str(root)}
    with (base / "desktop.log").open("wb") as log:
        desktop = subprocess.Popen([str(exe)], env=env, stdout=log, stderr=log, cwd=base)
        worker = None
        try:
            for _ in range(60):
                if desktop.poll() is not None:
                    raise RuntimeError("Desktop closed during fresh launch")
                try:
                    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                        rows = db.execute("SELECT success FROM _sqlx_migrations").fetchall()
                    if rows and all(row[0] for row in rows):
                        break
                except sqlite3.OperationalError:
                    pass
                time.sleep(1)
            else:
                raise RuntimeError("The downloaded Mac app did not initialize its private workspace")
            print("Fresh Mac launch", arch, len(rows), "migrations", flush=True)
            run(quick, "-I", "-B", scripts / "qualify-english-dictation.py", "--config", runtime,
                "--worker", assets / "dictation_worker.py", "--audio", base / "mic.wav")
            # The desktop stays open against the same private installation.
            # The benchmark supplies both tracks, never a physical microphone.
            worker = subprocess.Popen([
                quick, "-I", "-B", str(scripts / "qualify-live-call.py"), "--config", str(runtime),
                "--microphone", str(base / "mic.wav"), "--system", str(base / "far.wav"),
                "--callhome", str(assets / "resources/callhome/ls_eend_callhome_step.onnx"),
                "--repeats", "120", "--pace", "--require-live",
            ], cwd=base)
            start = time.monotonic()
            for minute in range(1, 20):
                try:
                    worker.wait(timeout=max(0, start + minute * 60 - time.monotonic()))
                    raise RuntimeError("The twenty-minute speech test ended early")
                except subprocess.TimeoutExpired:
                    pass
                if desktop.poll() is not None:
                    raise RuntimeError("Desktop closed during the generated call")
                print("Mac speech memory", json.dumps({"arch": arch, "minute": minute,
                      "worker_mib": resident(worker.pid)}), flush=True)
            if worker.wait(timeout=150) != 0 or desktop.poll() is not None:
                raise RuntimeError("The long Mac test did not complete cleanly")
            print("Mac download verified", arch, "two tracks, 20 minutes", flush=True)
        finally:
            for process in (worker, desktop):
                if process and process.poll() is None:
                    process.terminate()
                    process.wait(timeout=15)


if __name__ == "__main__":
    if sys.platform != "darwin" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise SystemExit("Only for the disposable macOS verification runner")
    with tempfile.TemporaryDirectory(prefix="oats-mac-check-") as directory:
        check(Path(sys.argv[1]).resolve(strict=True), Path(directory).resolve())
