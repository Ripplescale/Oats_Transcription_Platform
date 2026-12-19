#!/bin/bash
# Call on a clean Mac after installing the private speech runtime.
set -euo pipefail
root=$1
wav=$2
python=$(/usr/bin/plutil -extract python_executable raw -o - "$root/runtime.json")
"$python" -I -B - "$root/runtime.json" "$wav" <<'PY'
import json
import os
import re
import resource
import sys
import time
from pathlib import Path

config = json.loads(Path(sys.argv[1]).read_text())
sys.path.insert(0, str(Path(config["worker_script"]).resolve().parent))
from sttbench.local_worker import disable_network, job_model
from sttbench.runtime import transcribe

disable_network()
spec, runtime = job_model(config, {"profile": "trelis-20", "language_mode": "english"})
if os.getenv("OATS_COMPARE_PRECISION"):
    runtime["dtype"] = os.environ["OATS_COMPARE_PRECISION"]
    if runtime["dtype"] == "bfloat16":
        from transformers import AutoModelForSpeechSeq2Seq
        from functools import partial
        AutoModelForSpeechSeq2Seq.from_pretrained = partial(
            AutoModelForSpeechSeq2Seq.from_pretrained, attn_implementation="eager")
    print("Diagnostic precision", runtime["dtype"], flush=True)
expected = {"meeting", "monday", "sales", "report", "budget"}
for iteration in range(2):
    start = time.perf_counter()
    result = transcribe(spec, Path(sys.argv[2]), {**runtime, "reuse_model": True, "max_new_tokens": 64})
    elapsed = time.perf_counter() - start
    if result["status"] != "ok":
        raise RuntimeError(result.get("error", "Decode failed"))
    words = expected.intersection(re.findall(r"[a-z]+", result["text"].lower()))
    print("Speech probe", json.dumps({
        "pass": iteration + 1, "device": runtime["device"],
        "seconds": round(elapsed, 2), "audio_seconds": result.get("audio_seconds"),
        "peak_mib": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 2**20, 1),
        "keywords": sorted(words), "text": result["text"][:160],
    }), flush=True)
    if len(words) < 3:
        raise RuntimeError("Expected at least three keywords from the generated sentence")
PY
