"""Time the same two audio sources while synthetic documents are being updated.

Only for the disposable recording check. Uses bounded arrays in memory, no user
documents, automation of Office, physical capture, or desktop permissions.
"""
from __future__ import annotations

from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import plistlib
import runpy
import sqlite3
import subprocess
import sys
import time
import zlib

HERE = Path(__file__).resolve()
SECONDS = 120


def document(kind):
    """One single-threaded task per document. Work in bursts with idle gaps."""
    import numpy as np
    rng = np.random.default_rng(73)
    if kind == "sheet":
        # 16 columns, one million rows. Recalculate totals and sort them.
        data = rng.random((16, 1_000_000))

        def update(index):
            data[0, index % data.shape[1]] *= .99
            net = np.sum(data[:8] * data[8:], axis=0)
            return int(np.argsort(net)[-1])
    elif kind == "slides":
        # 32 uncompressed HD slides. Composite one layer and compress a preview.
        data = rng.integers(0, 256, (32, 1080, 1920, 4), dtype=np.uint8)

        def update(index):
            a, b = data[index % len(data)], data[(index + 1) % len(data)]
            image = (a >> 1) + (b >> 1)
            preview = image[::2, ::2].copy()
            return len(zlib.compress(preview, 1))
    else:
        raise ValueError("Unknown synthetic activity")
    print("ready", data.nbytes, flush=True)
    if sys.stdin.readline().strip() != "start":
        return
    started, cpu = time.monotonic(), time.process_time()
    index, result = 0, 0
    while time.monotonic() - started < SECONDS + 1:
        result += update(index)
        index += 1
        time.sleep(.025)
    print(json.dumps(dict(task=kind, data_mib=round(data.nbytes / 2**20, 2),
                          seconds=round(time.monotonic() - started, 2), iterations=index,
                          cpu_s=round(time.process_time() - cpu, 2), check=result)), flush=True)


def open_window(stack, helpers, root, assets, test):
    """Open the actual downloaded app against the disposable workspace."""
    db = root / "meeting_minutes.sqlite"
    if os.name == "nt":
        exe = assets / "Oats English Preview.exe"
        env = os.environ.copy()
        assert db.is_file()
    else:
        contents = assets.parent
        name = plistlib.loads((contents / "Info.plist").read_bytes())["CFBundleExecutable"]
        exe = contents / "MacOS" / name
        env = {**os.environ, "STTAPP_DATA_DIR": str(root)}
        if not db.exists():
            with closing(sqlite3.connect(db)) as conn:
                conn.execute("VACUUM")
    log = stack.enter_context((test / "desktop.log").open("xb"))
    process = stack.enter_context(helpers["started"](
        [exe], cwd=exe.parent, env=env, stdout=log, stderr=log))
    for _ in range(60):
        time.sleep(1)
        if process.poll() is not None:
            raise RuntimeError("The test desktop closed on launch")
        try:
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
                rows = conn.execute("SELECT success FROM _sqlx_migrations").fetchall()
            if rows and all(r[0] for r in rows):
                return process
        except sqlite3.OperationalError:
            pass
    raise RuntimeError("The desktop did not finish setup")


def sample(helpers, desktop, speech, recorder):
    # The window stays open on its own. Audio goes through a separate real
    # recorder and worker. Exclude the two synthetic document processes.
    assert all(p.poll() is None for p in (desktop, speech, recorder))
    if os.name == "nt":
        # Count private resident pages in each disjoint process tree, including
        # WebView2. This avoids double counting memory shared across trees.
        cmd = ("$ErrorActionPreference = 'Stop'; "
               f"$d = & ./scripts/measure-windows-memory.ps1 -AppId {desktop.pid} -RequireWebView; "
               f"$s = & ./scripts/measure-windows-memory.ps1 -AppId {speech.pid}; "
               f"$r = & ./scripts/measure-windows-memory.ps1 -AppId {recorder.pid}; "
               "@($d.private_resident_mib,$s.private_resident_mib,$r.private_resident_mib,"
               "$d.webview_mib) | ConvertTo-Json -Compress")
        sizes = json.loads(subprocess.check_output(
            ["pwsh", "-NoProfile", "-NonInteractive", "-Command", cmd],
            cwd=HERE.parents[2], timeout=30))
        assert len(sizes) == 4 and all(float(s) > 0 for s in sizes)
        result = dict(measure="private_mib", window=sizes[0], speech=sizes[1], recorder=sizes[2],
                      combined=round(sum(sizes[:3]), 1), webview_in_window=sizes[3])
    else:
        # RSS can count shared pages more than once and the Mac window's
        # WebKit processes are hosted separately. Never sum these readings.
        result = dict(measure="rss_mib", main_desktop=helpers["resident"](desktop),
                      speech=helpers["resident"](speech), recorder=helpers["resident"](recorder))
    print("Concurrent call memory", json.dumps(result), flush=True)


def main():
    helpers = runpy.run_path(str(HERE.with_name("run.py")))
    temp = Path(os.environ["RUNNER_TEMP"]).resolve()
    base = temp / "oats-recording-test"
    if os.name == "nt":
        assets = base / "verified"
        rev = (assets / "SOURCE-COMMIT.txt").read_text().strip()
        root = Path(os.environ["LOCALAPPDATA"]).resolve() / "OatsEnglishPreview" / rev[:12]
    else:
        assets = base / "oats.app/Contents/Resources"
        root = base / "speech workspace"
    config = helpers["read"](root / "runtime.json")
    assert config["network_inference"] is False and config["preview_english_path"]
    env = {**os.environ, "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1",
           "VECLIB_MAXIMUM_THREADS": "1", "MKL_NUM_THREADS": "1"}
    original = base / "timed"
    run_root = temp / "oats-multitasking"
    test = run_root / "oats-recording-test/timed"
    test.mkdir(parents=True)
    inputs = [(original / name).read_bytes() for name in ("mic.raw", "far.raw")]
    (test / "markers.json").write_bytes((original / "markers.json").read_bytes())
    bench = runpy.run_path(str(HERE.parents[1] / "qualify-live-call.py"))
    print("Multitasking test begin", os.environ["PLATFORM"], os.cpu_count(), flush=True)
    with ExitStack() as stack:
        desktop = open_window(stack, helpers, root, assets, test)
        tasks = [stack.enter_context(helpers["started"](
            [config["python_executable"], "-I", "-B", HERE, kind], cwd=test,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env
        )) for kind in ("sheet", "slides")]
        for child in tasks:
            assert child.stdout.readline().startswith("ready ")
        memory = [helpers["resident"](child) for child in tasks]
        for child in tasks:
            child.stdin.write("start\n")
            child.stdin.flush()
        observer = None

        def start_counters(speech, recorder):
            nonlocal observer
            if os.name == "nt":
                observer = stack.enter_context(helpers["started"]([
                    "pwsh", "-NoProfile", "-NonInteractive", "-File", HERE.with_name("windows-samples.ps1"),
                    "-Desktop", desktop.pid, "-Speech", speech.pid, "-Recorder", recorder.pid,
                    "-Sheet", tasks[0].pid, "-Slides", tasks[1].pid,
                ], cwd=test))

        helpers["record"](test, assets, config, bench, inputs, SECONDS, True, on_begin=start_counters,
                          sample_processes=lambda speech, recorder: sample(helpers, desktop, speech, recorder))
        if observer is not None:
            assert observer.wait(timeout=12) == 0
        assert desktop.poll() is None
        for child, resident in zip(tasks, memory):
            assert child.wait(timeout=12) == 0
            result = json.loads(child.stdout.readline())
            assert result["iterations"] > 0 and result["seconds"] >= SECONDS
            print("Document activity", json.dumps(dict(result, initial_mib=resident)), flush=True)
    subprocess.run(["node", HERE.parents[1] / "qualify-live-panel.cjs", "--generated", "--timed"],
                   check=True, timeout=120, env={**env, "RUNNER_TEMP": str(run_root),
                   "OATS_CALL_SECONDS": str(SECONDS)})
    print("Multitasking test complete", os.environ["PLATFORM"], flush=True)


if __name__ == "__main__":
    if os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise SystemExit("Only for the disposable recording check")
    if len(sys.argv) == 1:
        main()
    else:
        document(sys.argv[1])
