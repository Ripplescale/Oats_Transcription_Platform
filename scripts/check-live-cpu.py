"""Compare both-track latency with and without an overdue-packet hint on Windows CI.

Use a single logical processor for the synthetic background work. The rest
of the host stays available to the recorder, OS and the other test threads.
"""
from __future__ import annotations

import contextlib
import ctypes as ct
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import threading
import time
import zlib

HERE = Path(__file__).resolve()
TOOLS = HERE.parent
LAB = HERE.parents[1] / "stt_lab"


def prepare():
    base = Path(os.environ["RUNNER_TEMP"]).resolve() / "oats-recording-test"
    setup = runpy.run_path(str(TOOLS / "recorder-check/run.py"))
    root, assets, audio = setup["prepare_windows"](base)
    config = root / "runtime.json"
    python = setup["read"](config)["python_executable"]
    speaker = assets / "resources/callhome/ls_eend_callhome_step.onnx"
    print("Launcher priority class", ct.windll.kernel32.GetPriorityClass(
          ct.c_void_p(ct.windll.kernel32.GetCurrentProcess())), flush=True)
    # Compare the normal Windows process class even if the CI agent runs
    # with a different priority. Reverse order to account for cache warming.
    for mode in ("normal", "catch-up", "catch-up", "normal"):
        subprocess.run([python, "-I", "-B", HERE, mode, config, speaker, *audio], cwd=base,
                       check=True, timeout=180, creationflags=subprocess.NORMAL_PRIORITY_CLASS)


def share_processor():
    kernel = ct.windll.kernel32
    current = ct.c_void_p(kernel.GetCurrentProcess())
    allowed, system = ct.c_size_t(0), ct.c_size_t(0)
    assert kernel.GetProcessAffinityMask(current, ct.byref(allowed), ct.byref(system))
    assert allowed.value.bit_count() >= 2
    bit = allowed.value & -allowed.value
    assert kernel.SetThreadAffinityMask(ct.c_void_p(kernel.GetCurrentThread()), ct.c_size_t(bit))


def compress_generated_audio(path):
    # Repeat compression of generated PCM in memory only. Bound both elapsed
    # time and processor count. Nothing is installed or left running.
    chunk = path.read_bytes()
    assert 32000 <= len(chunk) < 2000000
    ready = threading.Barrier(11, timeout=10)
    totals = []
    start = time.monotonic()
    def compress():
        share_processor()
        ready.wait()
        count = 0
        while time.monotonic() - start < 60:
            zlib.compress(chunk, 3)
            count += 1
        totals.append(count)
    workers = [threading.Thread(target=compress) for _ in range(10)]
    for thread in workers:
        thread.start()
    ready.wait()
    for thread in workers:
        thread.join()
    assert len(totals) == len(workers) and min(totals) > 0
    print("Background compression", sum(totals), "generated clips", flush=True)


def test():
    mode, config, speaker, mic, far = sys.argv[1:]
    assert mode in ("normal", "catch-up")
    sys.path.insert(0, str(LAB))
    from sttbench import live_stream
    kernel = ct.windll.kernel32
    thread = ct.c_void_p(kernel.GetCurrentThread())
    def settings():
        process = ct.c_void_p(kernel.GetCurrentProcess())
        allowed, system = ct.c_size_t(0), ct.c_size_t(0)
        ok = kernel.GetProcessAffinityMask(process, ct.byref(allowed), ct.byref(system))
        return dict(process_class=kernel.GetPriorityClass(process), level=kernel.GetThreadPriority(thread),
                    allowed_cpus=allowed.value.bit_count() if ok else 0,
                    hint_available=live_stream._windows_call_thread() is not None)

    print("Thread settings", settings(), flush=True)
    assert kernel.GetThreadPriority(thread) == 0, settings()
    with live_stream.catch_up(True):
        assert kernel.GetThreadPriority(thread) == 1, settings()
    assert kernel.GetThreadPriority(thread) == 0, settings()
    script = TOOLS / "qualify-live-call.py"
    sys.argv = [str(script), "--lab", str(LAB), "--config", config, "--callhome", speaker,
                "--microphone", mic, "--system", far, "--marks", str(Path(mic).parent),
                "--pace", "--repeats", "9"]
    hint = live_stream.catch_up
    counters = dict(mode=mode, packets=0, late=0, helped=0)
    comparison = None

    @contextlib.contextmanager
    def observe(late):
        nonlocal comparison
        assert kernel.GetThreadPriority(thread) == 0, ("before", settings(), counters)
        if counters["packets"] == 9:
            # The model and both streams have started. Constrain just the
            # recognition thread and compare the same 60s of competition.
            share_processor()
            print("Pinned thread settings", settings(), flush=True)
            comparison = subprocess.Popen([sys.executable, "-I", "-B", HERE, "compress", mic],
                                          creationflags=subprocess.NORMAL_PRIORITY_CLASS)
        counters["packets"] += 1
        counters["late"] += int(late)
        with hint(late and mode == "catch-up"):
            level = kernel.GetThreadPriority(thread)
            assert level == int(late and mode == "catch-up"), ("during", level, late, settings(), counters)
            counters["helped"] += level
            yield
        assert kernel.GetThreadPriority(thread) == 0, ("after", settings(), counters)

    live_stream.catch_up = observe
    print("Trial mode", mode, flush=True)
    try:
        runpy.run_path(str(script), run_name="__main__")
    finally:
        if comparison is not None:
            assert comparison.wait(timeout=70) == 0
    assert comparison is not None
    assert counters["packets"] == 90 and kernel.GetThreadPriority(thread) == 0
    print("Scheduling test", json.dumps(counters), flush=True)


if __name__ == "__main__":
    if os.name != "nt" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise SystemExit("Only for the disposable Windows call test")
    if len(sys.argv) == 1:
        prepare()
    elif sys.argv[1] == "compress":
        compress_generated_audio(Path(sys.argv[2]))
    else:
        test()
