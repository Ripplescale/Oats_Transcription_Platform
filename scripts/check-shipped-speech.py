"""Exercise the downloaded English worker and compare the two Mac speech routes.

Only on fresh test hosts. Use the same two generated 20 s tracks in separate
processes. This checks process peaks with all audio ready, not live latency.
Use the real-time recording and panel tests to measure the latter.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import tempfile
import time


HERE = Path(__file__).resolve()
TOOLS = HERE.parent
REPEATS = 2


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def measure(mode, runtime, speaker, mic, far):
    config = read(runtime)
    assert config["network_inference"] is False and config["preview_english_path"]
    lab = Path(config["worker_script"]).resolve(strict=True).parent
    sys.path.insert(0, str(lab))
    from sttbench import local_worker
    assert Path(local_worker.__file__).resolve() == lab / "sttbench/local_worker.py"
    local_worker.disable_network()
    bench = runpy.run_path(str(TOOLS / "qualify-live-call.py"))
    inputs = [bench["samples"](p, 48000) for p in (mic, far)]
    assert inputs[0] != inputs[1]
    config["callhome_model"] = str(speaker.resolve(strict=True))
    profile, engine = {
        "english": ("nemotron-20", "zipformer"),
        "full-english": ("nemotron-20", "zipformer"),
        "full-trelis": ("trelis-10", "trelis"),
    }[mode]
    with tempfile.TemporaryDirectory(prefix="paired-english-") as temporary:
        base = Path(temporary).resolve()
        session, job = base / "capture", base / "job"
        session.mkdir()
        job.mkdir()
        events = bench["prepare"](session, inputs, REPEATS, 48000, False)
        (session / "session.json").write_text(json.dumps({"session_id": "synthetic"}))
        (session / "timeline.jsonl").write_text("".join(events), encoding="utf-8")
        request = dict(job_id="paired", session_dir=str(session), profile=profile,
                       workflow_role="live-final", language_mode="english")
        cfg, req = base / "runtime.json", job / "request.json"
        cfg.write_text(json.dumps(config), encoding="utf-8")
        req.write_text(json.dumps(request), encoding="utf-8")
        start = time.perf_counter()
        status = local_worker.run(cfg, req)
        elapsed = time.perf_counter() - start
        peak = bench["memory_usage"]()["peak_mib"]
        if status["state"] != "complete":
            raise RuntimeError(status.get("error") or "Speech did not complete")
        assert not status.get("live_speaker_error"), status.get("live_speaker_error")
        numbered, found = 0, []
        for i, track in enumerate(bench["TRACKS"]):
            rows = [s for s in status["segments"] if s["source_track"] == track]
            cursor = 0
            for row in rows:
                assert row["model_id"] == engine and row["start_seconds"] == cursor
                cursor = row["end_seconds"]
                if row.get("live_speakers", {}).get("slots"):
                    assert track == "system"
                    numbered += 1
            assert cursor == len(events)
            text = " ".join(r["text"] for r in rows).lower()
            words = re.findall("[a-z]+", text)
            assert not set(words) & bench["KEYWORDS"][1-i]
            found.append(sum(min(words.count(w), REPEATS) for w in bench["KEYWORDS"][i]))
        result = dict(platform=os.environ["PLATFORM"], mode=mode, engine=engine, peak_mib=peak,
                      duration_s=len(events), processing_s=round(elapsed, 3), numbered=numbered,
                      keywords=found, audio_sha256=hashlib.sha256(b"".join(inputs) * REPEATS).hexdigest())
        print("Matched speech", json.dumps(result), flush=True)
        assert min(found) >= 3 * REPEATS and numbered > 0 and peak > 100


def second_mac_voice(base, original):
    """Use an already-available second English system voice if the runner has one."""
    listed = subprocess.check_output(["say", "-v", "?"], text=True)
    candidates = ("Daniel", "Samantha", "Karen", "Alex", "Moira", "Tessa", "Reed")
    phrase = ("We can deliver the first order on Friday. Please confirm the price and "
              "the shipping address. We will update the customer.")
    for voice in candidates:
        if not re.search(r"^" + voice + r"\s+en[_-]", listed, re.MULTILINE):
            continue
        aiff, wav = base / f"{voice}.aiff", base / f"{voice}.wav"
        subprocess.run(["say", "-v", voice, "-r", "159", "-o", aiff, phrase], check=True, timeout=30)
        subprocess.run(["afconvert", aiff, wav, "-f", "WAVE", "-d", "LEI16@16000", "-c", "1"],
                       check=True, timeout=30)
        if wav.read_bytes() != original.read_bytes():
            print("Alternate generated voice", voice, flush=True)
            return wav
    print("No different English voice available on this host", flush=True)
    return None


def check_additional_rates(python, runtime, speaker, audio, base, env, windows):
    """Time the 44.1 kHz resampler and the direct 16 kHz path in clean processes."""
    common = [python, "-I", "-B", TOOLS / "qualify-live-call.py",
              "--config", runtime, "--callhome", speaker, "--microphone", audio[0],
              "--system", audio[1], "--pace", "--repeats", "6", "--require-live"]
    for rate in (44100, 16000):
        args = [*common, "--source-rate", str(rate)]
        if windows:
            args.extend(["--marks", audio[0].parent])
        subprocess.run(args, cwd=base, env=env, check=True, timeout=180)
    if windows:
        subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-File",
                        TOOLS / "alternate-voice.ps1", "-Folder", base],
                       cwd=base, env=env, check=True, timeout=45)
        path = base / "alternate-computer.wav"
        second = path if path.exists() else None
    else:
        second = second_mac_voice(base, audio[1])
    if second is not None:
        assert second.read_bytes() != audio[1].read_bytes()
        # Use a fresh worker and report all six estimates, including repeated
        # or missing numbers. Check both saved and unfinished text for labels.
        subprocess.run([*common, "--second-system", second, "--source-rate", "48000"],
                       cwd=base, env=env, check=True, timeout=180)


def main():
    setup = runpy.run_path(str(TOOLS / "recorder-check/run.py"))
    base = Path(os.environ["RUNNER_TEMP"]).resolve() / "oats-recording-test"
    windows = sys.platform == "win32"
    root, assets, audio = setup["prepare_windows" if windows else "prepare_mac"](base)
    runtime = root / "runtime.json"
    speaker = assets / "resources/callhome/ls_eend_callhome_step.onnx"
    env = {**os.environ, "STTAPP_PARENT_PID": str(os.getpid()), "OPENBLAS_NUM_THREADS": "1",
           "OMP_NUM_THREADS": "1", "MKL_NUM_THREADS": "1", "HF_HUB_OFFLINE": "1",
           "TRANSFORMERS_OFFLINE": "1"}
    results = []

    def check(mode):
        before = runtime.read_bytes()
        python = read(runtime)["python_executable"]
        output = subprocess.check_output([python, "-I", "-B", HERE, mode, runtime, speaker, *audio],
                                         cwd=base, env=env, text=True, timeout=1200)
        print(output, flush=True)
        results.append(json.loads(next(line.split("Matched speech ", 1)[1]
                                       for line in output.splitlines() if line.startswith("Matched speech "))))
        assert before == runtime.read_bytes()
        assert results[-1]["audio_sha256"] == results[0]["audio_sha256"]

    check("english")
    quick = read(runtime)["python_executable"]
    # Verify the installed worker, including the exact NumPy, SciPy and
    # CPU speaker runtime used inside the package. Only the tests come
    # from the checkout. Avoid picking up the developer's Python modules.
    config = read(runtime)
    lab = Path(config["worker_script"]).resolve(strict=True).parent
    tests = TOOLS.parent / "stt_lab/tests"
    if windows:
        # This is the self-contained English ZIP. Its dedicated Python ships
        # the four wheels together, with no dependency on an Oats install.
        package_check = """
from pathlib import Path
import sys
import numpy, scipy.signal, onnxruntime, sherpa_onnx
python = Path(sys.executable).resolve(strict=True)
packages = (python.parent / "Lib/site-packages").resolve(strict=True)
assert python.is_relative_to(Path(sys.argv[1]).resolve(strict=True))
for module in (numpy, scipy, onnxruntime, sherpa_onnx):
    assert Path(module.__file__).resolve(strict=True).is_relative_to(packages), module.__name__
assert onnxruntime.__version__ == "1.30.0"
print("Packaged Windows speaker module", onnxruntime.__version__, flush=True)
"""
        subprocess.run([quick, "-I", "-B", "-c", package_check, root],
                       check=True, env=env, cwd=base, timeout=90)
    verify = ("import pathlib,sys,unittest; sys.path[:0]=sys.argv[1:3]; "
              "from sttbench import live_stream, local_worker, live_speakers; "
              "assert all(pathlib.Path(m.__file__).resolve().parents[1]==pathlib.Path(sys.argv[1]) "
              "for m in (live_stream, local_worker, live_speakers)); "
              "unittest.main(module=None, argv=['package-check', '-v', 'test_live_stream', 'test_live_speakers'])")
    subprocess.run([quick, "-I", "-B", "-c", verify, lab, tests], check=True,
                   env={**env, "TMPDIR": str(base.resolve())}, cwd=base, timeout=180)
    check_additional_rates(quick, runtime, speaker, audio, base, env, windows)
    ffmpeg = assets / "ffmpeg.exe" if windows else assets.parent / "MacOS/ffmpeg"
    quality_env = os.environ.copy()
    if not windows:
        quality_env["SSL_CERT_FILE"] = subprocess.check_output(
            [quick, "-I", "-B", "-c", "import certifi; print(certifi.where())"], text=True).strip()
    # Fetch only the seven pinned public examples. The test verifies the source
    # audio and text hashes before disabling networking for recognition.
    quality = subprocess.run([quick, "-I", "-B", TOOLS / "qualify-live-english.py",
                              "--config", runtime, "--ffmpeg", ffmpeg], cwd=base, env=quality_env, timeout=480)
    subprocess.run([quick, "-I", "-B", TOOLS / "qualify-live-turns.py", runtime, speaker, ffmpeg],
                   check=True, cwd=base, env=quality_env, timeout=620)
    if not windows:
        # Upgrade the same Mac workspace, then compare engines with an identical
        # interpreter, configuration, recorder input and speaker estimator.
        setup["run"](base / "python/bin/python3", "-I", "-B", assets / "mac-setup/stt_lab/tools/setup_macos.py",
                     "--data-root", root)
        check("full-trelis")
        check("full-english")
        before, after = results[1:]
        print("Paired peaks", json.dumps(dict(platform=os.environ["PLATFORM"],
              trelis_mib=before["peak_mib"], english_mib=after["peak_mib"],
              saved_mib=round(before["peak_mib"] - after["peak_mib"], 1))), flush=True)
    quality.check_returncode()


if __name__ == "__main__":
    if os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise SystemExit("Only for the disposable speech test")
    if len(sys.argv) == 1:
        main()
    else:
        measure(sys.argv[1], *map(Path, sys.argv[2:]))
