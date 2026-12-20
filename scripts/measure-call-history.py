"""Windows-only diagnostic for latency while publishing a long transcript.

Run on an isolated hosted machine using the verified preview archive. No
customer audio, installed models, network requests or machine policy changes.
'History' simulates the size of an older status file. Its generated rows are
archived metadata, never speech, timed words or input to the recognizer.
"""
from __future__ import annotations

import contextlib
import ctypes as ct
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import time
import threading

HERE = Path(__file__).resolve()
TOOLS = HERE.parent
SECONDS = 90
MODES = ["original", "preview"]


def prior_rows():
    # Use complete structured records so this exercises the cost of parsing
    # and encoding old rows in addition to the number of bytes on disk.
    rows = []
    for second in range(0, 3600, 5):
        for track in ("microphone", "system"):
            chunks = []
            for offset in range(second, second+5):
                file = f"tracks/{track}/{offset:08}.wav"
                chunks.append(dict(file=file, sequence=offset, sha256=hashlib.sha256(file.encode()).hexdigest()))
            text = "An older sentence in the synthetic transcript."
            provenance = dict(backend="sherpa_onnx", model_id="zipformer", mode="streaming",
                              device="cpu", language="english", offline=True)
            recognition = dict(text=text, status="ok", warnings=[], segments=[], audio_seconds=5,
                               provenance=provenance, timing=dict(inference_seconds=0.7))
            rows.append(dict(id=f"old-{second}-{track}", start_seconds=second, end_seconds=second+5,
                             profile="nemotron-20", source_track=track, text=text, timestamp_kind="audio_window",
                             recognition=recognition, recognition_original=recognition,
                             audio_provenance=dict(source_chunks=chunks, uncovered_seconds=0, overlap_seconds=0),
                             quality_flags=[], speaker=None, alternative=None, model_id="zipformer"))
    return rows


def launcher():
    setup = runpy.run_path(str(TOOLS / "recorder-check/run.py"))
    base = Path(os.environ["RUNNER_TEMP"]).resolve() / "oats-recording-test"
    root, assets, audio = setup["prepare_windows"](base)
    config = root / "runtime.json"
    python = setup["read"](config)["python_executable"]
    speaker = assets / "resources/callhome/ls_eend_callhome_step.onnx"
    print("Verified revision", (assets / "SOURCE-COMMIT.txt").read_text().strip(), flush=True)
    # Reverse test order to limit bias from a changing host.
    for mode in MODES + MODES[::-1]:
        out = subprocess.check_output([python,"-I","-B",HERE,"observe",mode,config,speaker,*audio],
                                      text=True, cwd=base, timeout=SECONDS+100,
                                      creationflags=subprocess.NORMAL_PRIORITY_CLASS)
        def unpack(prefix):
            return json.loads(next(row[len(prefix):] for row in out.splitlines() if row.startswith(prefix)))
        speech = unpack("Live result ")
        timing = unpack("Stage result ")
        words = unpack("Word result ")
        competing = int(next(row.split()[2] for row in out.splitlines() if row.startswith("Background compression ")))
        keys = ("word_start_to_worker_p50", "word_start_to_worker_p95", "remote_segments",
                "lag_after_10s_p95", "lag_final_10s_p95", "finish_s", "first_partial_s", "first_live_label_s",
                "coverage", "numbered_segments", "keywords", "speaker_estimates")
        print("History comparison", json.dumps(dict(**timing,**words,compressions=competing,
                **{k:speech[k] for k in keys})), flush=True)
        assert speech["coverage"] == [SECONDS,SECONDS] and speech["engine"]=="zipformer"
        assert speech["numbered_segments"] == speech["remote_segments"] > 0
        assert speech["speaker_estimates"] == "available" and timing["steps"] == SECONDS
        assert timing["mode"] == mode and timing["resets"] == SECONDS
        assert timing["stalled_at"] >= 10 and timing["bytes"] > 2_000_000
        assert timing["recovery_s"] is not None
        assert timing["final_queue"] == 10 and timing["stop_s"] > 0
        assert (timing["advances"] > 0 if mode == "preview" else timing["advances"] == 0)
        assert timing["late_on_stop"] == (9 if mode == "preview" else 0)
        assert speech["measured_word_count"] == words["timed"] == SECONDS - 10


def observe():
    mode, config, speaker, mic, far = sys.argv[2:]
    assert mode in MODES
    runtime = Path(config).resolve(strict=True)
    root = Path(json.loads(runtime.read_text(encoding="utf-8-sig"))["worker_script"]).resolve(strict=True).parent
    assert root.is_relative_to(runtime.parent)
    sys.path.insert(0,str(root))
    from sttbench import local_worker
    # Keep the source clock and the transcript observer outside the worker.
    def run_separate(cfg, request):
        subprocess.run([sys.executable, "-I", "-B", HERE, "worker", mode, cfg, request, mic, root],
                       check=True, timeout=SECONDS+75,
                       env=dict(os.environ,STTAPP_PARENT_PID=str(os.getpid())),
                       creationflags=subprocess.NORMAL_PRIORITY_CLASS)
        return json.loads((request.parent / "status.json").read_bytes())
    local_worker.run = run_separate
    common = runpy.run_path(str(TOOLS / "qualify-live-call.py"))
    class Probe:
        def packet(self,wall,sent,progress):
            pass

        @staticmethod
        def final(words, duration):
            delays = [value for (n,_,_),value in words.items() if n>=1]
            print("Word result",json.dumps(dict(timed=len(delays),worst_s=round(max(delays),3),
                    above_four=sum(v>4 for v in delays))),flush=True)
    main = common["main"]
    main.__globals__["PaceTrace"] = Probe
    sys.argv = [str(TOOLS / "qualify-live-call.py"),"--config",config,"--callhome",speaker,
                "--microphone",mic,"--system",far,"--marks",str(Path(mic).parent),
                "--repeats",str(SECONDS//10),"--source-rate","48000","--pace","--trace"]
    # Run only on one logical processor. Keep the competition alive for
    # the last ten queued packets. Its cleanup is outside the speech timer.
    def compress():
        subprocess.run([sys.executable, "-I", "-B", TOOLS / "check-live-cpu.py",
                        "compress", mic, "60"], check=True,
                       creationflags=subprocess.NORMAL_PRIORITY_CLASS)
    busy = threading.Timer(50, compress)
    busy.start()
    try:
        main()
    finally:
        busy.cancel()
        busy.join()


def worker():
    mode,cfg,request,mic,lab = sys.argv[2:]
    assert mode in MODES
    cfg,request,lab = map(Path,(cfg,request,lab))
    assert Path(json.loads(cfg.read_bytes())["worker_script"]).resolve(strict=True).parent == lab.resolve(strict=True)
    sys.path.insert(0,str(lab))
    from sttbench import local_worker as app, live_stream
    assert Path(app.__file__).resolve() == lab / "sttbench/local_worker.py"
    app.disable_network()
    competitor = TOOLS / "check-live-cpu.py"
    share = runpy.run_path(str(competitor))["share_processor"]
    kernel = ct.windll.kernel32
    thread = ct.c_void_p(kernel.GetCurrentThread())
    assert kernel.GetThreadPriority(thread)==0 and live_stream._windows_call_thread() is not None
    original = live_stream.catch_up
    read = app.journal_snapshot
    save = app.write_json
    send = app._LiveDrafts.send
    history = prior_rows()
    stats = dict(mode=mode, steps=0, resets=0, late=0, hints=0, late_on_stop=0,
                 stalled_at=0, advances=0, final_queue=0, stop_s=0., writes=0)
    stopped = None
    interrupted = False
    released = None
    stats["recovery_s"] = None

    def publish(path, payload):
        nonlocal released
        if path.name == "status.json":
            payload["superseded_segments"] = history
        if path.name == "live-progress.json":
            stats["writes"] += 1
            if interrupted and not stats["stalled_at"]:
                # Simulate a slow write, distinct from a denied atomic swap.
                stats["stalled_at"] = stats["steps"]
                time.sleep(5)
                stats["advances"] = stats["steps"] - stats["stalled_at"]
                released = time.perf_counter()
        written = save(path, payload)
        if (path.name == "live-progress.json" and written is not False and released is not None
                and stats["recovery_s"] is None and payload["processed_audio_seconds"] > stats["stalled_at"]
                and payload["backlog_seconds"] <= 1):
            stats["recovery_s"] = round(time.perf_counter() - released, 3)
        return written

    def snapshot(session, cache):
        nonlocal interrupted, stopped
        if stats["steps"] == 15 and not interrupted:
            # Introduce a real queue on both sides before the slow draft.
            time.sleep(4)
            interrupted = True
        value = read(session, cache)
        if stats["steps"] == SECONDS - 10 and stopped is None:
            # The input clock continues independently, so both cases see
            # exactly ten seconds still to be decoded when Stop arrives.
            deadline = time.monotonic() + 20
            while not value[1]:
                assert time.monotonic() < deadline
                time.sleep(.02)
                value = read(session, cache)
            share()
            stopped = time.perf_counter()
            stats["final_queue"] = int(value[2]) - stats["steps"]
        return value

    @contextlib.contextmanager
    def schedule(late):
        apply = late and (mode == "preview" or stopped is None)
        stats["steps"] += 1
        stats["late"] += int(late)
        with original(apply):
            level = kernel.GetThreadPriority(thread)
            assert level == int(apply)
            stats["hints"] += level
            if stopped is not None:
                stats["late_on_stop"] += level
            yield
        assert kernel.GetThreadPriority(thread) == 0
        stats["resets"] += 1

    if mode == "original":
        # Hold constant the archive, models, input, fake history, background
        # work and observer. Disable just the two queue changes in memory.
        app._LiveDrafts.send = lambda instance, doc, behind: send(instance, doc, False)
    app.journal_snapshot = snapshot
    app.write_json = publish
    live_stream.catch_up = schedule
    outcome = app.run(cfg, request)
    assert outcome["state"] == "complete" and stopped is not None
    stats["stop_s"] = round(time.perf_counter() - stopped, 3)
    stats["bytes"] = (request.parent / "status.json").stat().st_size
    print("Stage result", json.dumps(stats), flush=True)


if __name__ == "__main__":
    if os.name != "nt" or os.environ.get("RUNNER_ENVIRONMENT")!="github-hosted":
        raise SystemExit("This check is for a disposable Windows worker")
    if len(sys.argv)==1:
        launcher()
    elif sys.argv[1]=="observe":
        observe()
    elif sys.argv[1]=="worker":
        worker()
