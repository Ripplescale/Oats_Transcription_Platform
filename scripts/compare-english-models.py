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
# Apache-2.0, https://huggingface.co/csukuangfj/sherpa-onnx-streaming-zipformer-en-20M-2023-02-17
REPO = "csukuangfj/sherpa-onnx-streaming-zipformer-en-20M-2023-02-17"
REV = "d42f2d9f7ca24806fb667456a18a9f1b60f70d16"
DIGESTS = {
    "decoder-epoch-99-avg-1.int8.onnx": "21e2a2acd961b3ac72f55be2f10f1a285e1b0b0ba010d7c0b6eab141411b163c",
    "encoder-epoch-99-avg-1.int8.onnx": "3810755ce7c3ab26b42a8bcf39d191308fa27fb0f53358823ba46141d03b7eb3",
    "joiner-epoch-99-avg-1.int8.onnx": "e085d73b593cf9b0707f370dbd656d58327d3fe36d80d849202ef81df02cb01e",
    "tokens.txt": "49e3c2646595fd907228b3c6787069658f67b17377c60aeb8619c4551b2316fb"
}
VARIANTS = ("preview", "greedy", "small")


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
    for scenario in ("speed", "timing", "quality"):
        for variant in VARIANTS:
            print("Testing", scenario, variant, flush=True)
            subprocess.run([python, "-I", "-B", HERE, scenario, variant, config, assets, small, *audio],
                           env=env, cwd=base, check=True)


def compare():
    scenario, variant = sys.argv[1:3]
    config, assets, small, mic, far = map(Path, sys.argv[3:])
    receipt = json.loads(config.read_text(encoding="utf-8-sig"))
    sys.path.insert(0, str(Path(receipt["worker_script"]).parent))
    from sttbench import live_english as pack, live_stream
    assert variant in VARIANTS
    model = Path(receipt["preview_english_path"])
    if variant == "small":
        # Only this process sees the alternative verified model and revision.
        model = small
        pack.SPEC.update(repo_id=REPO, source_revision=REV)
        pack.HASHES = {role: DIGESTS[file] for role, file in pack.FILES.items()}
    elif variant == "greedy":
        pack.SPEC["decoding"].update(method="greedy_search")
    pack.verify(model)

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
