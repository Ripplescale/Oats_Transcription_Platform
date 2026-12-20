"""Diagnostic only. Compare 90 seconds or ten minutes of generated speech on Windows.

A run reports timing failures as data so the next memory budget can be
measured too. The separate download and recorder checks enforce the goals.
The app does not impose a working set quota or pin threads to processors.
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

HERE = Path(__file__).resolve()
TOOLS = HERE.parent
CPU = TOOLS / "check-live-cpu.py"
SCENARIOS = {
    "sustained": [("shipped", 352)],
    "standard": [("shipped", 0)],
    "recovery": [(mode, size) for size in (0, 320, 352)
                 for mode in ("shipped", "short-hold", "short-hold", "shipped")],
    "budget": [("shipped", n) for n in (0, 192, 224, 256, 288, 320, 0)],
    "scheduling": [(name, 192) for name in
                   ("shipped", "no-competition", "serial", "short-hold", "follow", "follow-hold", "both", "batch", "shipped")],
}


def source_rate():
    rate = int(os.environ.get("OATS_TEST_SOURCE_RATE", "48000"))
    if rate not in (44100, 48000):
        raise ValueError("Expected a 44.1 or 48 kHz call")
    return rate


def duration():
    return 600 if os.environ["EXPERIMENT"] in ("sustained", "standard") else 90


def run_all():
    seconds = duration()
    setup = runpy.run_path(str(TOOLS / "recorder-check/run.py"))
    base = Path(os.environ["RUNNER_TEMP"]).resolve() / "oats-recording-test"
    root, assets, audio = setup["prepare_windows"](base)
    config = root / "runtime.json"
    python = setup["read"](config)["python_executable"]
    speaker = assets / "resources/callhome/ls_eend_callhome_step.onnx"
    for name, limit in SCENARIOS[os.environ["EXPERIMENT"]]:
        output = subprocess.check_output([python, "-I", "-B", HERE, name, str(limit), config, speaker, *audio],
                                         cwd=base, text=True, timeout=seconds + 130, creationflags=subprocess.NORMAL_PRIORITY_CLASS)
        print(output, flush=True)
        def item(label):
            return json.loads(next(line[len(label):] for line in output.splitlines() if line.startswith(label)))
        report, metrics = item("Live result "), item("Measured work ")
        assert report["source_rate"] == source_rate()
        assert report["engine"] == "zipformer" and report["coverage"] == [seconds, seconds]
        assert report["numbered_segments"] and report["speaker_estimates"] == "available"
        assert report["measured_word_count"] and report["possible_words"] == seconds - 10
        assert metrics["steps"] == seconds
        met = (report["measured_word_count"] == seconds - 10 and report["word_start_to_worker_p95"] <= 4
               and report["lag_after_10s_p95"] <= 3 and report["finish_s"] <= 4
               and report["numbered_segments"] == report["remote_segments"])
        print("Budget result", json.dumps(dict(mode=name, source_rate=source_rate(), cap_mib=limit, met_target=met,
              words=report["measured_word_count"], p95=report["word_start_to_worker_p95"],
              typical=report["word_start_to_worker_p50"], engine_peak_mib=report["peak_mib"],
              peak_commit_mib=report["peak_commit_mib"], numbered=report["numbered_segments"],
              first_label_s=report["first_live_label_s"], **metrics)), flush=True)


def trial():
    name, raw, config, speaker, mic, far = sys.argv[1:]
    seconds = duration()
    competition = 480 if seconds == 600 else 60
    limit = int(raw)
    assert (name, limit) in SCENARIOS[os.environ["EXPERIMENT"]]
    runtime = Path(config).resolve(strict=True)
    lab = Path(json.loads(runtime.read_text(encoding="utf-8-sig"))["worker_script"]).resolve(strict=True).parent
    assert lab.is_relative_to(runtime.parent)
    sys.path.insert(0, str(lab))
    from sttbench import live_stream as live
    from sttbench.live_speakers import MeetingSpeakers
    assert Path(live.__file__).resolve() == lab / "sttbench/live_stream.py"
    shared = runpy.run_path(str(CPU))
    kernel = ct.windll.kernel32
    process, thread = ct.c_void_p(kernel.GetCurrentProcess()), ct.c_void_p(kernel.GetCurrentThread())
    assert kernel.GetPriorityClass(process) == 32 and kernel.GetThreadPriority(thread) == 0
    if limit:
        assert kernel.SetProcessWorkingSetSizeEx(process, ct.c_size_t(2**20), ct.c_size_t(limit * 2**20), 4)

    class Memory(ct.Structure):
        _fields_ = [("cb", ct.c_uint32), ("faults", ct.c_uint32), ("values", ct.c_size_t * 9)]

    def counters():
        mem = Memory()
        mem.cb = ct.sizeof(mem)
        assert ct.windll.psapi.GetProcessMemoryInfo(process, ct.byref(mem), mem.cb)
        cpu = os.times()
        return mem.faults, cpu.user, cpu.system

    def delta(now, before):
        return dict(zip(("faults", "user_cpu_s", "kernel_cpu_s"),
                        (round(x - y, 3) for x, y in zip(now, before))))

    stats = dict(steps=0, late=0, boosted=0, decode_s=0., decode_cpu=0., labels_s=0., labels_cpu=0.,
                 label_steps=0, load_labels_s=0., load_labels_cpu=0.)
    lock = threading.Lock() if name in ("serial", "both") else contextlib.nullcontext()
    original_run = MeetingSpeakers._run
    original_offer = MeetingSpeakers.offer

    def measure_speakers(self):
        from sttbench.callhome import CallhomeStream
        load = CallhomeStream.__init__
        advance = CallhomeStream.push

        def measured_init(instance, *args, **kwargs):
            start, cpu = time.perf_counter(), time.thread_time()
            result = load(instance, *args, **kwargs)
            stats["load_labels_s"] = time.perf_counter() - start
            stats["load_labels_cpu"] = time.thread_time() - cpu
            return result

        def measured_push(instance, *args, **kwargs):
            with lock:
                start, cpu = time.perf_counter(), time.thread_time()
                result = advance(instance, *args, **kwargs)
                stats["labels_s"] += time.perf_counter() - start
                stats["labels_cpu"] += time.thread_time() - cpu
                stats["label_steps"] += 1
                return result

        CallhomeStream.__init__ = measured_init
        CallhomeStream.push = measured_push
        original_run(self)

    def grouped(self, rows, end, final):
        # Keep every source row and call the same speaker graph for all of them.
        if final or end >= self.limit / 16000 + 3:
            original_offer(self, rows, end, final)

    queued = None

    def follow(self, rows, end, final):
        nonlocal queued
        if final:
            queued = None
            original_offer(self, rows, end, True)
        elif end > self.limit / 16000:
            queued = (self, rows, end)

    MeetingSpeakers._run = measure_speakers
    if name in ("follow", "follow-hold"):
        MeetingSpeakers.offer = follow
    if name == "batch":
        MeetingSpeakers.offer = grouped

    hint, busy, until = live.catch_up, None, 0.
    first = counters()
    before = None

    @contextlib.contextmanager
    def observe(late):
        nonlocal busy, until, before, queued
        assert kernel.GetThreadPriority(thread) == 0
        if stats["steps"] == 9:
            shared["share_processor"]()
            before = counters()
            if name != "no-competition":
                busy = subprocess.Popen([sys.executable, "-I", "-B", CPU, "compress", mic, str(competition)],
                                        creationflags=subprocess.NORMAL_PRIORITY_CLASS)
        stats["steps"] += 1
        stats["late"] += int(late)
        active = late or (name in ("short-hold", "both", "follow-hold") and time.perf_counter() < until)
        with lock, hint(active):
            assert kernel.GetThreadPriority(thread) == int(active)
            stats["boosted"] += int(active)
            start, cpu = time.perf_counter(), time.thread_time()
            yield
            elapsed = time.perf_counter() - start
            stats["decode_s"] += elapsed
            stats["decode_cpu"] += time.thread_time() - cpu
            if late or elapsed > .55:
                until = time.perf_counter() + 4.
        assert kernel.GetThreadPriority(thread) == 0
        if queued is not None:
            instance, rows, end = queued
            queued = None
            # Both test channels always advance by exactly one second per step.
            original_offer(instance, rows, min(end, stats["steps"]), False)

    live.catch_up = observe
    script = TOOLS / "qualify-live-call.py"
    sys.argv = [str(script), "--config", config, "--callhome", speaker,
                "--microphone", mic, "--system", far, "--marks", str(Path(mic).parent),
                "--source-rate", str(source_rate()), "--pace", "--trace", "--repeats", str(seconds // 10)]
    try:
        runpy.run_path(str(script), run_name="__main__")
    finally:
        if busy is not None:
            assert busy.wait(timeout=competition + 15) == 0
    assert stats["label_steps"] >= seconds and before
    end = counters()
    stats.update(delta(end, first))
    print("Measured work", json.dumps({**{k: round(v, 3) for k, v in stats.items()},
                                      "after_start": delta(end, before)}), flush=True)


if __name__ == "__main__":
    if os.name != "nt" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise SystemExit("Only for the disposable Windows speech test")
    if len(sys.argv) == 1:
        run_all()
    else:
        trial()
