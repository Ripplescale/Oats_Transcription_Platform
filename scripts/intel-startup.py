"""Profile the installed English decoder on a disposable Intel Mac.

This isolates process start, imports, file checks, transducer construction and
initial two-sided decode. It is not an end-to-end test. The two seconds of
synthesized samples are already available when the decoder loads.
"""
from __future__ import annotations

import sys
import time

ENTRY = time.monotonic()
import json
import os
from pathlib import Path
import platform

HERE = Path(__file__).resolve()
HELPERS = HERE.parent / "recorder-check"


def probe(base, mode, origin):
    timing = {}
    last = (origin, 0., 0.)

    def mark(phase):
        nonlocal last
        now = time.monotonic(), time.process_time(), time.thread_time()
        timing[phase] = [round(stop - start, 4) for start, stop in zip(last, now)]
        last = now

    mark("entry")
    config = json.loads((base / "speech workspace/runtime.json").read_text())
    sys.path.insert(0, str(Path(config["worker_script"]).parent))
    from sttbench.local_worker import job_model
    spec, runtime = job_model(config, dict(profile="nemotron-20", workflow_role="live-final",
                                           language_mode="english"))
    assert spec["id"] == "zipformer"
    runtime["speech_gate"] = config.get("speech_gate")
    for key in ("OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "OMP_NUM_THREADS"):
        os.environ[key] = "1"
    if mode in ("limited", "hint"):
        os.environ["VECLIB_MAXIMUM_THREADS"] = "1"
    import ctypes
    libc = ctypes.CDLL(None)
    old = libc.qos_class_self()
    if mode == "hint" and old < 0x19:
        assert libc.pthread_set_qos_class_self_np(0x19, 0) == 0
    qos = libc.qos_class_self()
    mark("worker")
    from sttbench.live_speakers import MeetingSpeakers

    buffers = [(base / f"{name}.raw").read_bytes() for name in ("mic", "far")]

    def samples(index, start, end):
        import numpy as np
        from sttbench.live_stream import decimate_48k
        data = np.frombuffer(buffers[index], dtype="<i2")[round(start*48000):round(end*48000)]
        assert len(data) == round((end-start)*48000)
        result = decimate_48k(data.astype(np.float32) / 32768)
        assert len(result) == round((end-start)*16000)
        return result

    def speaker():
        model = base / "oats.app/Contents/Resources/resources/callhome/ls_eend_callhome_step.onnx"
        assert model.is_file()
        return MeetingSpeakers(str(model), base, lambda path, rows, a, b: (samples(1, a, b),))

    speakers = None if mode == "later" else speaker()
    from sttbench.live_stream import Decoder, Track
    import importlib.metadata
    importlib.metadata.version("sherpa-onnx")
    mark("modules")
    import sherpa_onnx
    mark("sherpa")
    from sttbench import live_english
    verify = live_english.verify

    def verified(*args, **kwargs):
        if mode in ("ort", "onnx"):
            import hashlib
            info = json.loads((base / mode / "trial.json").read_text())
            for k, path in info["files"].items():
                with Path(path).open("rb") as stream:
                    assert hashlib.file_digest(stream, "sha256").hexdigest() == info["hashes"][k]
        else:
            info = verify(*args, **kwargs)
        mark("verify")
        return info

    live_english.verify = verified
    decoder = Decoder(spec, runtime)
    mark("load")
    ready = time.monotonic() - origin
    if speakers is None:
        speakers = speaker()
    speakers.offer([dict(start_seconds=0., end_seconds=2.)], 2., True)
    import numpy as np
    tracks = [Track(name, 0.) for name in ("microphone", "system")]
    for i in range(2):
        for index, track in enumerate(tracks):
            track.feed(decoder, i+1., (samples(index, i, i+1), np.ones(16000, bool), [], 0))
        mark(f"feed{i}")
        assert decoder.decode(tracks, lambda: True)
        mark(f"decode{i}")
    end = time.monotonic() - origin
    if qos != old:
        assert libc.pthread_set_qos_class_self_np(old, 0) == 0
    speakers.thread.join(timeout=20)
    assert not speakers.error and speakers.finished, speakers.error
    words = [t.text for t in tracks]
    assert "monday" in words[0].lower() and "friday" in words[1].lower(), words
    import resource
    print("Intel probe", json.dumps(dict(mode=mode, qos=[old, qos], entry_s=round(ENTRY-origin, 4),
            ready_s=round(ready, 4), decoded_s=round(end, 4), text=words, stages=timing,
            peak_mib=round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 2**20, 1))), flush=True)



def optimize(base):
    """Compare machine-local graph preparation with original verified files.

    Only in this disposable fixture. A result must meet all word checks before
    even being considered. An optimized file is never an app model receipt.
    """
    import hashlib
    import onnxruntime as ort
    config = json.loads((base / "speech workspace/runtime.json").read_text())
    sys.path.insert(0, str(Path(config["worker_script"]).parent))
    from sttbench import live_english
    verified = live_english.verify(config["preview_english_path"])
    import resource
    for kind in ("onnx", "ort"):
        target = base / kind
        target.mkdir()
        files = {}
        started = time.monotonic()
        for name, value in verified["files"].items():
            if name == "tokens":
                files[name] = value
                continue
            path = target / (name + "." + kind)
            options = ort.SessionOptions()
            options.intra_op_num_threads = options.inter_op_num_threads = 1
            options.optimized_model_filepath = str(path)
            options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_EXTENDED
            model = ort.InferenceSession(value, sess_options=options, providers=["CPUExecutionProvider"])
            assert model.get_inputs() and model.get_outputs()
            del model
            files[name] = str(path)
        hashes = {}
        for key, value in files.items():
            with Path(value).open("rb") as stream:
                hashes[key] = hashlib.file_digest(stream, "sha256").hexdigest()
        (target / "trial.json").write_text(json.dumps(dict(files=files, hashes=hashes)))
        print("Trial graph", json.dumps(dict(kind=kind, total_bytes=sum(Path(s).stat().st_size for s in files.values()),
              seconds=round(time.monotonic()-started,3), peak_mib=round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 2**20,1))), flush=True)


def main():
    from contextlib import ExitStack
    import runpy
    import subprocess
    temp = Path(os.environ["RUNNER_TEMP"]).resolve()
    base = temp / "oats-recording-test"
    setup = runpy.run_path(str(HELPERS / "run.py"))
    bench = runpy.run_path(str(HERE.with_name("qualify-live-call.py")))
    doc = runpy.run_path(str(HELPERS / "multitasking.py"))
    root, assets, _ = setup["prepare_mac"](base)
    for name, data in zip(("mic.raw", "far.raw"), setup["marked_audio"](base, bench)):
        (base / name).write_bytes(data)
    assert setup["RATE"] == 48000
    config = setup["read"](root / "runtime.json")
    python = config["python_executable"]
    env = {**os.environ, "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1",
           "VECLIB_MAXIMUM_THREADS": "1", "MKL_NUM_THREADS": "1"}
    print("CPUs", os.cpu_count(), "timings are seconds for wall, process CPU, thread CPU", flush=True)
    if os.environ.get("OATS_COMPARE_GRAPHS") == "1":
        subprocess.run([python, "-I", "-B", HERE, base, "optimize"], cwd=base, check=True, timeout=240)
        cases = ("control", "onnx", "ort", "control", "ort", "onnx", "control")
    else:
        cases = ("control", "hint", "limited", "later", "later", "limited", "hint", "control")
    with ExitStack() as stack:
        desktop = doc["open_window"](stack, setup, root, assets, base)
        tasks = [stack.enter_context(setup["started"](
            [python, "-I", "-B", HELPERS / "multitasking.py", kind], cwd=base,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env
        )) for kind in ("sheet", "slides")]
        for child in tasks:
            assert child.stdout.readline().startswith("ready ")
        for child in tasks:
            child.stdin.write("start\n")
            child.stdin.flush()
        failed = []
        for mode in cases:
            assert all(p.poll() is None for p in [desktop, *tasks]), "Document load ended"
            trial = subprocess.run([python, "-I", "-B", HERE, base, mode, str(time.monotonic())],
                                   cwd=base, timeout=50)
            if trial.returncode:
                failed.append(mode)
                print("Unusable case", mode, trial.returncode, flush=True)
            assert all(p.poll() is None for p in [desktop, *tasks]), "Document load ended"
        assert not failed, failed


if __name__ == "__main__":
    if (os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted" or
            sys.platform != "darwin" or platform.machine() != "x86_64"):
        raise SystemExit("Use a disposable Intel Mac")
    if len(sys.argv) == 1:
        main()
    elif sys.argv[2] == 'optimize':
        optimize(Path(sys.argv[1]))
    else:
        probe(Path(sys.argv[1]), sys.argv[2], float(sys.argv[3]))
