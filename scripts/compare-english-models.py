"""Measure a smaller CPU recognizer on an isolated Windows build machine.

Each invocation uses a fresh process and the same speech runtime and two
generated tracks. The optional public voice check reuses the pinned fixtures
in qualify-live-english.py. No test changes the app or an installed model.
"""
from __future__ import annotations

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
# Apache-2.0. Compare a second candidate after the 20M model spoke on a quiet control.
REPO = "csukuangfj/sherpa-onnx-streaming-zipformer-en-2023-06-26"
REV = "672fbf1b30579d6585301139bb363f42a0ad4a24"
DIGESTS = {
    "decoder-epoch-99-avg-1-chunk-16-left-128.int8.onnx": "98da299f471e38bb4e1a8df579b8cc9122d6039576a77e357b3c60f17dd83b02",
    "encoder-epoch-99-avg-1-chunk-16-left-128.int8.onnx": "563fde436d16cf7607cf408cd6b30909819d03162652ef389c2450ced3f45ac1",
    "joiner-epoch-99-avg-1-chunk-16-left-128.int8.onnx": "d944208d660d67c8d72cd2acaeac971fa5ceb8c80e76c1968148846fedd6e297",
    "tokens.txt": "49e3c2646595fd907228b3c6787069658f67b17377c60aeb8619c4551b2316fb",
}
VARIANTS = ("preview", "compact")


def prepare():
    other = runpy.run_path(str(TOOLS / "recorder-check/run.py"))
    base = Path(os.environ["RUNNER_TEMP"]).resolve() / "oats-recording-test"
    root, assets, audio = other["prepare_windows"](base)
    config = root / "runtime.json"
    python = other["read"](config)["python_executable"]
    small = base / "smaller-english"
    small.mkdir()
    for name, expected in DIGESTS.items():
        dst = small / name
        url = f"https://huggingface.co/{REPO}/resolve/{REV}/{name}"
        other["run"]("curl.exe", "--fail", "--silent", "--show-error", "--location", "--proto", "=https",
                     "--retry", "3", "--max-time", "180", "--output", dst, url)
        assert hashlib.sha256(dst.read_bytes()).hexdigest() == expected
    # Benchmark with the shipped private Python interpreter, in fresh processes.
    env = {**os.environ, "OPENBLAS_NUM_THREADS": "1", "MKL_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"}
    for scenario in ("speed", "timing", "pressure", "quality"):
        for variant in VARIANTS:
            print("Speech candidate", scenario, variant, flush=True)
            subprocess.run([python, "-I", "-B", HERE, scenario, variant, config, assets, small, *audio],
                           env=env, cwd=base, check=True, timeout=240,
                           creationflags=subprocess.NORMAL_PRIORITY_CLASS)


def compare():
    scenario, variant = sys.argv[1:3]
    config, assets, small, mic, far = map(Path, sys.argv[3:])
    receipt = json.loads(config.read_text(encoding="utf-8-sig"))
    sys.path.insert(0, str(Path(receipt["worker_script"]).parent))
    from sttbench import live_english as pack, live_stream
    assert variant in VARIANTS
    model = Path(receipt["preview_english_path"])
    if variant == "compact":
        # Only this process sees the alternative verified model and revision.
        model = small
        pack.SPEC.update(repo_id=REPO, source_revision=REV)
        pack.FILES = {role: next(f for f in DIGESTS if f.startswith(role)) for role in pack.FILES}
        pack.HASHES = {role: DIGESTS[file] for role, file in pack.FILES.items()}
        # Use the new graph layout only in this alternative model's test process.
        import sherpa_onnx
        factory = sherpa_onnx.OnlineRecognizer.from_transducer

        def zipformer2(**params):
            assert params["model_type"] == "zipformer"
            params["model_type"] = "zipformer2"
            return factory(**params)

        sherpa_onnx.OnlineRecognizer.from_transducer = staticmethod(zipformer2)
    pack.verify(model)

    if scenario == "pressure":
        # Run the same 90 s pressure test, with 60 s of competition and a
        # hard limit for resident pages. Do not alter the activated config.
        receipt["preview_english_path"] = str(model)
        selected = config.with_name(f"compare-{variant}.json")
        with selected.open("x", encoding="utf-8") as f:
            json.dump(receipt, f)
        script = TOOLS / "measure-call-pressure.py"
        os.environ["EXPERIMENT"] = "budget"
        sys.argv = [str(script), "shipped", "192", str(selected),
                    str(assets / "resources/callhome/ls_eend_callhome_step.onnx"), str(mic), str(far)]
        runpy.run_path(str(script))["trial"]()
        return

    if scenario == "quality":
        script = TOOLS / "qualify-live-english.py"
        sys.argv = [str(script), "--config", str(config), "--english", str(model),
                    "--ffmpeg", str(assets / "ffmpeg.exe")]
        runpy.run_path(str(script), run_name="__main__")
        return

    script = TOOLS / "qualify-live-call.py"
    assert scenario in ("speed", "timing")
    args = ["--pace", "--marks", str(mic.parent), "--repeats", "6"] if scenario == "timing" else ["--repeats", "24"]
    sys.argv = [str(script), "--config", str(config), "--english", str(model),
                "--microphone", str(mic), "--system", str(far),
                "--callhome", str(assets / "resources/callhome/ls_eend_callhome_step.onnx"), *args]

    start = time.process_time()
    original = live_stream.Decoder.decode
    cpu = 0.

    def timed(*args, **kwargs):
        nonlocal cpu
        then = time.thread_time()
        try:
            return original(*args, **kwargs)
        finally:
            cpu += time.thread_time() - then

    live_stream.Decoder.decode = timed
    runpy.run_path(str(script), run_name="__main__")
    print("Decoder cost", json.dumps(dict(variant=variant, scenario=scenario, decoder_cpu_s=round(cpu, 3),
          total_cpu_s=round(time.process_time()-start, 3))), flush=True)


if __name__ == "__main__":
    if os.name != "nt" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise SystemExit("Only for the temporary Windows comparison runner")
    if len(sys.argv) == 1:
        prepare()
    else:
        compare()
