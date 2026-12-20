"""Windows-only diagnostic for latency while publishing a long transcript.

Run on an isolated hosted machine using the verified preview archive. No
customer audio, installed models, network requests or machine policy changes.
'History' simulates the size of an older status file. Its generated rows are
archived metadata, never speech, timed words or input to the recognizer.
"""
from __future__ import annotations

from collections import deque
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
MODES = ["shipped", "after", "reuse", "reuse-follow"]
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
        if mode.startswith("reuse"):
            assert timing["reused"] > 0
        assert speech["measured_word_count"] == words["timed"] == SECONDS-10
        keys = ("word_start_to_worker_p50", "word_start_to_worker_p95", "remote_segments",
                "lag_after_10s_p95", "lag_final_10s_p95", "finish_s", "first_partial_s", "first_live_label_s")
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
    from sttbench.live_speakers import MeetingSpeakers
    if SHARED:
        run_speakers = MeetingSpeakers._run

        def run_shared(instance):
            share()
            return run_speakers(instance)
        MeetingSpeakers._run = run_shared

    stats = dict(mode=mode, shared=SHARED, steps=0, late=0, hints=0, decode_s=0., feed_s=0.,
                 resets=0, protected_s=0., status_s=0., progress_s=0., late_status_s=0.,
                 writes=0, bytes=0, journal_s=0., main_wav_s=0., speaker_wav_s=0., reused=0)
    busy = None
    previous_late = False
    history = prior_rows()
    until = 0.
    handoff = None
    queue = deque(maxlen=3)
    lock = threading.Lock()
    main_id = threading.get_ident()
    audio = app.window_pcm
    send = MeetingSpeakers.offer

    def on_tracks(instance, rows, end, final):
        nonlocal handoff
        if mode=="shipped" or (final and end <= stats["steps"]):
            send(instance, rows, end, final)
        elif final or end > stats["steps"]:
            handoff = (instance, rows, end, final)

    def sound(session, rows, start, end, **kwargs):
        before = time.perf_counter()
        is_speaker = threading.get_ident() != main_id
        reuse = mode.startswith("reuse")
        if is_speaker and reuse:
            with lock:
                for first,last,block in queue:
                    if start==first and end==last:
                        stats["reused"] += 1
                        return block
        value = audio(session, rows, start, end, **kwargs)
        stats["speaker_wav_s" if is_speaker else "main_wav_s"] += time.perf_counter()-before
        if reuse and not is_speaker and handoff is not None and rows is handoff[1]:
            with lock:
                queue.append((start,end,value))
        return value

    def restore():
        assert kernel.GetThreadPriority(thread) == 0
        stats["resets"] += 1

    def snapshot(session,cache):
        restore()
        start = time.perf_counter()
        value = read(session,cache)
        stats["journal_s"] += time.perf_counter()-start
        return value

    def timed_feed(*args, **kwargs):
        start = time.perf_counter()
        feed(*args, **kwargs)
        stats["feed_s"] += time.perf_counter()-start

    @contextlib.contextmanager
    def schedule(late):
        nonlocal busy, previous_late, until, handoff
        previous_late = late
        if stats["steps"]==9:
            share()
            busy = subprocess.Popen([sys.executable,"-I","-B",competitor,"compress",mic,"60"],
                                    creationflags=subprocess.NORMAL_PRIORITY_CLASS)
        stats["steps"] += 1
        stats["late"] += int(late)
        if late:
            until = time.perf_counter() + 4.
        active = late or (mode=="reuse-follow" and time.perf_counter()<until)
        with original(active):
            level = kernel.GetThreadPriority(thread)
            assert level == int(active)
            stats["hints"] += level
            start = time.perf_counter()
            yield
            elapsed = time.perf_counter() - start
            stats["decode_s"] += elapsed
            if level:
                stats["protected_s"] += elapsed
        restore()
        if handoff is not None:
            instance,rows,end,final = handoff
            handoff = None
            # The test tracks advance in exact one-second steps. Keep
            # the speaker pass aligned with the processed audio.
            send(instance,rows,min(end,stats["steps"]),final and end<=stats["steps"])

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

    app.window_pcm = sound
    MeetingSpeakers.offer = on_tracks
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
