"""Open the verified Windows preview while feeding its worker two synthetic streams."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time


def check_busy_history(inside, process):
    """Hold an ordinary Windows reader longer than the old retry timeout."""
    start = time.monotonic()
    while time.monotonic() - start < 60 and process.poll() is None:
        paths = list(inside.glob("oats-live-test-*/job/live-progress.json"))
        if len(paths) == 1:
            progress = json.loads(paths[0].read_bytes())
            if progress["processed_audio_seconds"] >= 12:
                break
        time.sleep(.2)
    else:
        raise RuntimeError("The synthetic call did not reach the file-sharing check")
    status = paths[0].with_name("status.json")
    with status.open("rb") as handle:
        before = handle.read()
        then = time.monotonic()
        time.sleep(7.5)
        held = round(time.monotonic() - then, 2)
        if status.read_bytes() != before or process.poll() is not None:
            raise RuntimeError("The worker exited or replaced a locked status file")
    last = json.loads(before)["segments_revision"]
    while time.monotonic() - then < 20 and process.poll() is None:
        time.sleep(.25)
        newer = json.loads(status.read_bytes())
        if newer["segments_revision"] > last:
            elapsed = round(time.monotonic() - then - held, 2)
            print("Busy history recovered", held, "seconds held,", elapsed, "seconds after release", flush=True)
            return
    raise RuntimeError("No fresh transcript after the Windows reader released the file")


def test(root: Path, desktop, repeats: int, limited: bool, locked=False):
    config = root / "runtime.json"
    speaker = Path("verified-preview/resources/callhome/ls_eend_callhome_step.onnx").resolve(strict=True)
    command = ["powershell.exe", "-NoProfile", "-NonInteractive", "-File",
               "scripts/test-live-windows.ps1", "-Config", str(config),
               "-Callhome", str(speaker), "-Repeats", str(repeats), "-Trace"]
    if limited:
        command.extend(["-WorkerMiB", "192"])
    env = os.environ.copy()
    if locked:
        inside = Path(env["RUNNER_TEMP"]) / "synthetic-lock-check"
        inside.mkdir()
        env.update(TMP=str(inside), TEMP=str(inside))
        print("Busy history trial", flush=True)
    with subprocess.Popen(command, env=env) as process:
        try:
            if locked:
                check_busy_history(inside, process)
            while process.poll() is None:
                if desktop.poll() is not None:
                    raise RuntimeError("The desktop closed during the synthetic call")
                time.sleep(2)
            if process.returncode:
                raise RuntimeError("The synthetic call failed its timing or coverage checks")
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=15)


def main():
    if os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted" or os.name != "nt":
        raise SystemExit("Use a disposable GitHub Windows runner")
    source = json.loads(Path("scripts/windows-call-source.json").read_text())
    app = Path("verified-preview/Oats English Preview.exe").resolve(strict=True)
    revision = (app.parent / "SOURCE-COMMIT.txt").read_text().strip()
    assert revision == source["revision"]
    local = Path(os.environ["LOCALAPPDATA"]).resolve()
    root = local / "OatsEnglishPreview" / revision[:12]
    database = root / "meeting_minutes.sqlite"
    assert not root.exists() and not (local / "STTApp/runtime.json").exists()
    start = time.perf_counter()
    with subprocess.Popen([str(app)], cwd=app.parent) as desktop:
        try:
            for _ in range(180):
                if desktop.poll() is not None:
                    raise RuntimeError("The downloaded app closed before startup")
                try:
                    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                        migrations = db.execute("SELECT success FROM _sqlx_migrations").fetchall()
                    if len(migrations) >= 10 and all(item[0] for item in migrations):
                        break
                except sqlite3.OperationalError:
                    pass
                time.sleep(1)
            else:
                raise RuntimeError("The fresh preview failed to initialize its test workspace")
            print("Windows launch", len(migrations), "migrations in", round(time.perf_counter() - start, 2),
                  "seconds", flush=True)
            config = root / "runtime.json"
            before = config.read_bytes()
            assert json.loads(before)["network_inference"] is False
            test(root, desktop, 360, False)
            test(root, desktop, 30, True)
            test(root, desktop, 24, False, locked=True)
            assert config.read_bytes() == before and desktop.poll() is None
            assert not (local / "STTApp/runtime.json").exists()
            print("Windows download verified", revision, flush=True)
        finally:
            if desktop.poll() is None:
                desktop.terminate()
                desktop.wait(timeout=15)


if __name__ == "__main__":
    main()
