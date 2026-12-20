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

HERE = Path(__file__).resolve()
TOOLS = HERE.parent
SECONDS = 90
MODES = ["shipped", "tick", "follow", "wake"]
SHARED = os.environ.get("OATS_SPEAKER_CORE") == "shared"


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
        assert speech["coverage"] == [SECONDS,SECONDS] and speech["engine"]=="zipformer"
        assert speech["numbered_segments"] == speech["remote_segments"] > 0
        assert speech["speaker_estimates"] == "available" and timing["steps"] == SECONDS
        assert timing["mode"] == mode and timing["hints"] >= timing["late"]
        assert timing["shared"] == SHARED and timing["resets"] >= SECONDS-1
        assert speech["measured_word_count"] == words["timed"] == SECONDS-10
        keys = ("word_start_to_worker_p50", "word_start_to_worker_p95", "remote_segments",
                "lag_after_10s_p95", "lag_final_10s_p95", "finish_s", "first_partial_s")
        print("History comparison", json.dumps(dict(**timing,**words,compressions=competing,
                **{k:speech[k] for k in keys})), flush=True)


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
    main()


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
    feed = live_stream.Track.feed
    if SHARED:
        from sttbench.live_speakers import MeetingSpeakers
        run_speakers = MeetingSpeakers._run

        def run_shared(instance):
            # Only this synthetic worker's speech and speaker threads use
            # the same busy CPU. No other host processor is loaded.
            share()
            return run_speakers(instance)
        MeetingSpeakers._run = run_shared

    stats = dict(mode=mode,shared=SHARED,steps=0,late=0,hints=0,extended=0,decode_s=0.,feed_s=0.,
                 resets=0,early=0,protected_s=0.,
                 status_s=0.,progress_s=0.,late_status_s=0.,writes=0,bytes=0,journal_s=0.)
    busy = guard = None
    previous_late = False
    history = prior_rows()
    until = opened = 0.

    def protect():
        nonlocal guard, opened
        assert guard is None
        guard = original(True)
        guard.__enter__()
        opened = time.perf_counter()
        assert kernel.GetThreadPriority(thread) == 1

    def restore():
        nonlocal guard
        if guard is not None:
            guard.__exit__(None,None,None)
            guard = None
            stats["protected_s"] += time.perf_counter() - opened
        assert kernel.GetThreadPriority(thread) == 0
        stats["resets"] += 1

    def snapshot(session,cache):
        nonlocal until
        restore()
        start = time.perf_counter()
        if mode=="wake" and start < until:
            protect()
            stats["early"] += 1
        value = read(session,cache)
        stats["journal_s"] += time.perf_counter()-start
        chunks,final,_,_ = value
        # In this diagnostic exactly one packet arrives on each side every
        # second, with an integer cursor and no dropouts or saved audio.
        late = not final and any(len(rows) >= stats["steps"]+2 for rows in chunks.values())
        pending = not final and any(len(rows) > stats["steps"] for rows in chunks.values())
        if late:
            until = time.perf_counter() + 4
        if mode != "shipped" and pending and (late or (mode != "tick" and start < until)):
            if guard is None:
                protect()
            stats["extended"] += 1
        else:
            restore()
        return value

    def timed_feed(*args, **kwargs):
        start = time.perf_counter()
        feed(*args, **kwargs)
        stats["feed_s"] += time.perf_counter()-start

    @contextlib.contextmanager
    def schedule(late):
        nonlocal busy, previous_late
        previous_late = late
        if stats["steps"]==9:
            share()
            busy = subprocess.Popen([sys.executable,"-I","-B",competitor,"compress",mic,"60"],
                                    creationflags=subprocess.NORMAL_PRIORITY_CLASS)
        stats["steps"] += 1
        stats["late"] += int(late)
        with (original(late) if guard is None else contextlib.nullcontext()):
            level = kernel.GetThreadPriority(thread)
            assert level == int(late or guard is not None)
            stats["hints"] += level
            start = time.perf_counter()
            yield
            elapsed = time.perf_counter() - start
            stats["decode_s"] += elapsed
            if level and guard is None:
                stats["protected_s"] += elapsed
        if guard is None:
            assert kernel.GetThreadPriority(thread)==0

    def publish(path,payload):
        is_status = path.name=="status.json"
        if is_status:
            payload["superseded_segments"] = history
        before = time.perf_counter()
        result = save(path,payload)
        elapsed = time.perf_counter()-before
        if is_status:
            stats["writes"] += 1
            stats["status_s"] += elapsed
            if previous_late:
                stats["late_status_s"] += elapsed
        else:
            stats["progress_s"] += elapsed
            restore()
        return result

    app.journal_snapshot = snapshot
    app.write_json = publish
    live_stream.catch_up = schedule
    live_stream.Track.feed = timed_feed
    try:
        outcome = app.run(cfg,request)
        assert outcome["state"]=="complete"
    finally:
        restore()
        if busy is not None:
            assert busy.wait(timeout=75)==0
    stats["bytes"] = (request.parent/"status.json").stat().st_size
    print("Stage result",json.dumps({k:round(v,4) if isinstance(v,float) else v
                                    for k,v in stats.items()}),flush=True)


if __name__ == "__main__":
    if os.name != "nt" or os.environ.get("RUNNER_ENVIRONMENT")!="github-hosted":
        raise SystemExit("This check is for a disposable Windows worker")
    if len(sys.argv)==1:
        launcher()
    elif sys.argv[1]=="observe":
        observe()
    elif sys.argv[1]=="worker":
        worker()
