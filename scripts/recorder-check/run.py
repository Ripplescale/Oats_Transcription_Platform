"""Pass generated 20 ms microphone and system callbacks into the real Oats source writer."""
from __future__ import annotations

from array import array
from contextlib import ExitStack, closing, contextmanager
import json
import os
from pathlib import Path
import platform
import re
import runpy
import shutil
import sqlite3
import subprocess
import time
import uuid
import wave

TOOLS = Path(__file__).resolve().parent.parent
TRACKS = ("microphone", "system")
RATE = 48000


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


def run(*arguments):
    subprocess.run(list(map(str, arguments)), check=True)


@contextmanager
def started(command, **options):
    with subprocess.Popen(list(map(str, command)), **options) as child:
        try:
            yield child
        finally:
            if child.poll() is None:
                child.terminate()
                child.wait(timeout=20)


def prepare_mac(base):
    arch = os.environ["PLATFORM"]
    assert platform.machine() == arch
    image = base / "verified" / f"Oats-{arch}.dmg"
    mount = base / "volume"
    mount.mkdir()
    app = base / "oats.app"
    run("hdiutil", "attach", image, "-readonly", "-nobrowse", "-mountpoint", mount)
    try:
        run("ditto", mount / "oats.app", app)
    finally:
        run("hdiutil", "detach", mount)
    run("codesign", "--verify", "--deep", "--strict", app)
    assets = app / "Contents/Resources"
    payload = assets / "mac-setup"
    run("tar", "-xzf", payload / "python.tar.gz", "-C", base)
    root = base / "speech workspace"
    run(base / "python/bin/python3", "-I", "-B", payload / "stt_lab/tools/setup_macos.py",
        "--data-root", root, "--english-only")
    for name, rate, words in (
        ("mic", 145, "The meeting starts at nine on Monday. Please bring the sales report and the new budget. We need to check the numbers."),
        ("far", 159, "We can deliver the first order on Friday. Please confirm the price and the shipping address. We will update the customer."),
    ):
        sound = base / (name + ".aiff")
        run("say", "-r", rate, "-o", sound, words)
        run("afconvert", sound, base / (name + ".wav"), "-f", "WAVE", "-d", "LEI16@16000", "-c", "1")
    return root, assets, [base / "mic.wav", base / "far.wav"]


def prepare_windows(base):
    assets = base / "verified"
    revision = (assets / "SOURCE-COMMIT.txt").read_text().strip()
    root = Path(os.environ["LOCALAPPDATA"]).resolve() / "OatsEnglishPreview" / revision[:12]
    assert not root.exists()
    dbfile = root / "meeting_minutes.sqlite"
    with started([assets / "Oats English Preview.exe"], cwd=assets) as desktop:
        for _ in range(160):
            if desktop.poll() is not None:
                raise RuntimeError("The standalone preview did not open")
            try:
                with closing(sqlite3.connect(dbfile.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                    results = db.execute("SELECT success FROM _sqlx_migrations").fetchall()
                if len(results) >= 10 and all(r[0] for r in results):
                    break
            except sqlite3.OperationalError:
                pass
            time.sleep(1)
        else:
            raise RuntimeError("First launch did not complete")
        command = ["powershell.exe", "-NoProfile", "-NonInteractive", "-File",
                   str(TOOLS / "test-live-windows.ps1"), "-Config", str(root / "runtime.json"),
                   "-Callhome", str(assets / "resources/callhome/ls_eend_callhome_step.onnx"),
                   "-Repeats", "3"]
        test = subprocess.run(command, stdout=subprocess.PIPE, text=True)
        print(test.stdout, flush=True)
        test.check_returncode()
        prefix = "Synthetic WAV and word timings in "
        audio = Path(next(s[len(prefix):] for s in test.stdout.splitlines() if s.startswith(prefix)))
    return root, assets, [audio / "mic-timed.wav", audio / "far-timed.wav"]


def marked_audio(base, bench):
    """Time the first word of each short sentence from its first audible sample."""
    phrases = [
        ["Monday works for me.", "Sales are up this month.", "Budget for this project."],
        ["Friday works for us.", "Shipping starts today.", "Price is the main issue."],
    ]
    if os.name == 'nt':
        write(base / "phrases.json", sum(phrases, []))
        run("powershell.exe", "-NonInteractive", "-NoProfile", "-File",
            TOOLS / "recorder-check/voices.ps1", base)
    else:
        for i, phrase in enumerate(sum(phrases, [])):
            sound = base / f"{i}.aiff"
            run("say", "-r", 145 if i < 3 else 159, "-o", sound, phrase)
            run("afconvert", sound, base / f"{i}.wav", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1")
    inputs, markers = [], []
    for side, (track, sentences) in enumerate(zip(TRACKS, phrases)):
        clip = array("h", [0]) * (10 * RATE)
        for index, (sentence, at) in enumerate(zip(sentences, (.58, 3.87, 7.12))):
            samples = array("h", bench["samples"](base / f"{side * 3 + index}.wav", RATE))
            voice = [i for i, s in enumerate(samples) if abs(s) >= 120]
            first = max(0, voice[0] - RATE // 20)
            segment = samples[first:voice[-1] + RATE // 20]
            offset = round(at * RATE) - (voice[0] - first)
            assert 0 < len(segment) < 2.8 * RATE and offset + len(segment) < len(clip)
            clip[offset:offset + len(segment)] = segment
            # One additional content word per sentence is unique on this track.
            confirm = (("works", "month", "project"), ("works", "today", "issue"))[side][index]
            assert confirm in sentence.lower()
            markers.append(dict(track=track, word=sentence.split()[0].lower(), confirm=confirm, start=at))
        inputs.append(clip.tobytes())
    write(base / "markers.json", markers)
    return inputs


def check_audio(capture, inputs, sample_count):
    events = [json.loads(row) for row in (capture / "timeline.jsonl").read_text().splitlines()]
    assert events[-1]["kind"] == "capture_finalized"
    assert not any(event["kind"] == "gap" for event in events)
    for track in TRACKS:
        packets = [item for item in events if item["kind"] == "audio_chunk" and item["track"] == track]
        assert len(packets) == sample_count // RATE + 1 and sum(p["sample_count"] for p in packets) == sample_count
        assert packets[-1]["sample_count"] == sample_count % RATE

    # Verify every byte, using one ten-second period at a time. Check the
    # first period sample by sample, then compare all repetitions and the tail.
    with ExitStack() as stack:
        sources = [stack.enter_context(wave.open(str(capture / (track + ".wav")), "rb"))
                   for track in (*TRACKS, "audio")]
        for source in sources:
            assert (source.getnchannels(), source.getframerate(), source.getsampwidth()) == (1, RATE, 2)
            assert source.getnframes() == sample_count
        blocks = [source.readframes(10 * RATE) for source in sources]
        saved = [array("h", block) for block in blocks]
        for expected, output in zip(inputs, saved):
            assert len(expected) == 2 * len(output) == 20 * RATE
            assert all(abs(a - b) <= 1 for a, b in zip(array("h", expected), output))
        assert len(saved[2]) == 10 * RATE
        assert all(min(32767, max(-32768, a + b)) == mix for a, b, mix in zip(*saved))
        for offset in range(10 * RATE, sample_count, 10 * RATE):
            frames = min(10 * RATE, sample_count - offset)
            for source, block in zip(sources, blocks):
                assert source.readframes(frames) == block[:2 * frames], f"Playback differs at frame {offset}"
    return len(events)


def resident(process):
    if os.name != "nt":
        return round(int(subprocess.check_output(["ps", "-o", "rss=", "-p", str(process.pid)])) / 1024, 1)
    import ctypes as ct

    class Counters(ct.Structure):
        _fields_ = [("size", ct.c_uint32), ("faults", ct.c_uint32), ("peak", ct.c_size_t),
                    ("current", ct.c_size_t), ("other", ct.c_size_t * 6)]

    data = Counters()
    data.size = ct.sizeof(data)
    if not ct.windll.psapi.GetProcessMemoryInfo(ct.c_void_p(int(process._handle)), ct.byref(data), data.size):
        raise ct.WinError()
    return round(data.current / 2**20, 1)


def check_speech(base, job, bench, duration, timed):
    keywords = bench["KEYWORDS"]
    if timed:
        markers = read(base / "markers.json")
        keywords = [{m["word"] for m in markers if m["track"] == track} for track in TRACKS]
    result = read(job / "status.json")
    assert result["state"] == "complete" and result["live_engine"] == "zipformer"
    assert not result.get("live_speaker_error")
    views = read(base / "generated-views.json")
    assert views[-1]["status"]["state"] == "complete" and not views[-1]["status"].get("live_partials")
    live = views[:-1]
    if len(live) < 30:
        raise RuntimeError(f"Only {len(live)} live updates")
    first, hits = {}, []
    for track, targets in zip(TRACKS, keywords):
        rows = [s for s in result["segments"] if s["source_track"] == track]
        cursor = 0
        for segment in rows:
            assert not segment.get("provisional") and segment["model_id"] == "zipformer"
            assert abs(cursor - segment["start_seconds"]) < 1 / RATE
            cursor = segment["end_seconds"]
        assert abs(cursor - duration) < 1 / RATE
        numbered = [row for row in rows if row.get("live_speakers", {}).get("slots")]
        assert bool(numbered) == (track == "system")
        text = " ".join(row["text"] for row in rows).lower()
        words = re.findall("[a-z]+", text)
        assert not set(words).intersection(keywords[1 - len(hits)])
        hits.append(sum(min(words.count(target), int(duration // 10)) for target in targets))
        if timed:
            # Preserve first-word accuracy separately from complete phrase coverage.
            example = " ".join(row["text"] for row in rows if row["start_seconds"] < 10)
            print("Generated speech check", track, json.dumps(dict(first_round=example,
                  word_totals={word: words.count(word) for word in sorted(targets)})), flush=True)
            for marker in markers:
                if marker["track"] == track:
                    assert max(words.count(marker[k]) for k in ("word", "confirm")) == int(duration // 10)
        for view in live:
            if any(row["source_track"] == track and row["text"].strip()
                   for row in view["status"].get("live_partials", [])):
                first[track] = round(view["at"], 3)
                break
    assert any(row.get("live_speakers", {}).get("slots") for snap in live
               for row in snap["status"].get("live_partials", []) if row["source_track"] == "system")
    lags = [max(0, v["at"] - v["status"]["processed_audio_seconds"])
            for v in live if v["status"]["processed_audio_seconds"] > 10]
    lag = bench["percentile"](lags, .95)
    stop = round(views[-1]["at"] - duration, 3)
    print("Recorder result", json.dumps(dict(platform=os.environ["PLATFORM"], frames=len(live),
          first_live_s=first, targets=hits, duration=duration, packet_lag_p95=lag, stop_s=stop,
          segments=len(result["segments"]), numbered_remote=len(numbered))), flush=True)
    if not timed and min(hits) < 12:
        raise RuntimeError("Too few target words on one of the overlapping channels")
    if len(first) != 2 or max(first.values()) > 8 or lag > 3 or stop > 5:
        raise RuntimeError("The integrated call missed a speech or latency check")


def main():
    if os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise SystemExit("Use a disposable GitHub runner")
    temp = Path(os.environ["RUNNER_TEMP"]).resolve()
    base = temp / "oats-recording-test"
    root, assets, paths = (prepare_windows if os.name == "nt" else prepare_mac)(base)
    config = read(root / "runtime.json")
    assert config["network_inference"] is False and config["preview_english_path"]
    bench = runpy.run_path(str(TOOLS / "qualify-live-call.py"))
    inputs = [bench["samples"](path, RATE) for path in paths]
    record(base, assets, config, bench, inputs, 45, False)
    timed = base / "timed"
    timed.mkdir()
    seconds = int(os.environ.get("OATS_CALL_SECONDS", "120"))
    assert seconds in (120, 3600)
    record(timed, assets, config, bench, marked_audio(timed, bench), seconds, True)


def record(base, assets, config, bench, inputs, seconds, timed, sample_processes=None, on_begin=None):
    sample_count = seconds * RATE + RATE * 3 // 8
    for name, data in zip(("mic", "far"), inputs):
        (base / (name + ".raw")).write_bytes(data)
    job = base / "synthetic job"
    job.mkdir()
    source = job / "worker source"
    shutil.copytree(Path(config["worker_script"]).parent, source)
    config = dict(config, worker_script=str(source / "worker.py"), registry_path=str(source / "models.json"),
                  callhome_model=str(assets / "resources/callhome/ls_eend_callhome_step.onnx"))
    runtime = job / "runtime-snapshot.json"
    write(runtime, config)
    tool = Path(os.environ["RUNNER_TEMP"]) / "oats-recorder-build/release/examples" / ("generated_capture.exe" if os.name == "nt" else "generated_capture")
    with started([tool, sample_count], cwd=base, stdout=subprocess.PIPE, stdin=subprocess.PIPE, text=True) as recorder:
        session_id = str(uuid.UUID(recorder.stdout.readline().strip()))
        capture = base / "synthetic recordings" / session_id
        assert (capture / "session.json").is_file()
        request = job / "request.json"
        write(request, dict(job_id="recorded", session_dir=str(capture), profile="nemotron-20",
                            workflow_role="live-final", language_mode="english"))
        python = config["models"]["nemotron"].get("python_executable") or config["python_executable"]
        command = [python, "-B", config["worker_script"], "--config", runtime, "--request", request]
        env = {**os.environ, "STTAPP_PARENT_PID": str(os.getpid()), "DO_NOT_TRACK": "1",
               "TRANSFORMERS_OFFLINE": "1", "HF_HUB_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1"}
        with started(command, cwd=base, env=env, stdin=subprocess.DEVNULL) as process:
            recorder.stdin.write("begin\n")
            recorder.stdin.flush()
            start = time.monotonic()
            if on_begin is not None:
                on_begin(process, recorder)
            for minute in range(1, seconds // 60):
                try:
                    recorder.wait(timeout=max(0, start + 60 * minute - time.monotonic()))
                    raise RuntimeError("The recorder ended early")
                except subprocess.TimeoutExpired:
                    pass
                assert process.poll() is None, "The speech process ended early"
                print("Recorder memory", json.dumps(dict(platform=os.environ["PLATFORM"], minute=minute,
                      speech_mib=resident(process), recorder_mib=resident(recorder))), flush=True)
                if sample_processes is not None:
                    sample_processes(process, recorder)
            code = recorder.wait(timeout=max(30, start + seconds + 150 - time.monotonic()))
            print(recorder.stdout.read().strip(), flush=True)
            if code or process.wait(timeout=15):
                status = job / "status.json"
                if status.exists():
                    print("Worker state", read(status).get("state"), read(status).get("error"), flush=True)
                raise RuntimeError("Recorder or worker did not finish")
    check_speech(base, job, bench, sample_count / RATE, timed)
    rows = check_audio(capture, inputs, sample_count)
    print("Verified playback", sample_count, "samples on each input and mix,", rows, "journal rows", flush=True)


if __name__ == "__main__":
    main()
