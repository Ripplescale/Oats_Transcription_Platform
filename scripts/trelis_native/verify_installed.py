"""Run committed two-track public audio through only the installed Mac worker."""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import time


def footprint(pid):
    usage = (ctypes.c_uint64 * 64)()
    if ctypes.CDLL("/usr/lib/libproc.dylib").proc_pid_rusage(pid, 4, ctypes.byref(usage)) != 0:
        raise RuntimeError("Missing physical footprint")
    return {"bytes": usage[9], "peak_bytes": usage[30]}


def check(root, app_pid):
    path = root / "runtime.json"
    config = json.loads(path.read_bytes())
    if set(config["models"]) != {"trelis"} or config["network_inference"]:
        raise RuntimeError("Expected Trelis-only offline setup")
    model = config["models"]["trelis"]
    if model["backend"] != "mlx" or not model["mlx_pair"] or not model["mac_live_ready"]:
        raise RuntimeError("Expected paired Trelis Metal worker")
    installed = Path(config["worker_script"]).resolve(strict=True).parent
    if not installed.is_relative_to(root.resolve()):
        raise RuntimeError("Unexpected worker location")
    sys.path.insert(0, str(installed))
    from sttbench import local_worker
    from sttbench.runtime.api import warmup

    local_worker.disable_network()
    fixtures = Path(os.environ["RUNNER_TEMP"]) / "trelis-probe"
    entries = json.loads((fixtures / "clips.json").read_bytes())
    spec, runtime = local_worker.job_model(config, {"profile": "trelis-10", "language_mode": "english"})
    start = time.monotonic()
    result = warmup(spec, runtime)
    if result["status"] != "ok":
        raise RuntimeError(result["error"])
    print("LOAD", round(time.monotonic() - start, 3), footprint(os.getpid()), flush=True)

    # Exact reference digests from the original FP32 Trelis run 50658603547.
    references = {
        0: "ce06517131c7f3617aa1c2091791b67d346a93d9797795dcea3e4b447eecbc4d",
        1: "c5ce20881dde5f8a21e3259ca2f5b3a39fa7fb6988a8424988dc402ec5161eca",
        2: "0d365b082e5347a37d881944eca26d41ff97ed6786766d92074670bdf8be73d2",
        4: "e8910ee986621db392561c70d0fb0594eec440dfc5cb9a4e477101c01224cf7d",
        7: "051be3806ebfa5a8d00c30b18b183d7b51e0d9c7e2768e36ef336381ebbe9127",
        8: "99827044a3e93a7eba797066a27ca715cb2311b6d9441e91b71879b5ab0d5241",
    }
    for number, indices in enumerate(((0, 1), (0, 1), (2, 4), (7, 8), (7, 8))):
        job = root / f"job-{number}"
        session = root / f"public-{number}"
        session.mkdir()
        job.mkdir()
        (session/"session.json").write_text(json.dumps(dict(session_id=session.name)))
        events = []
        for track, i in zip(local_worker.TRACKS, indices):
            target = session / (track + ".wav")
            shutil.copyfile(fixtures / f"{i}.wav", target)
            events.append(dict(kind="audio_chunk", track=track, sequence=0, file=target.name,
                               start_seconds=0, end_seconds=10, sample_count=160000, sample_rate=16000,
                               sha256=hashlib.sha256(target.read_bytes()).hexdigest()))
        events.extend([dict(kind="capture_stopped", at_seconds=10), dict(kind="capture_finalized")])
        (session/"timeline.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
        request = job / "request.json"
        request.write_text(json.dumps(dict(job_id=job.name, profile="trelis-10", session_dir=str(session),
                                           language_mode=entries[indices[0]]["language"], workflow_role="live-final")))
        start = time.monotonic()
        report = local_worker.run(path, request)
        elapsed = time.monotonic() - start
        if report["state"] != "complete":
            raise RuntimeError(report.get("error", report["state"]))
        rows = {seg["source_track"]: seg for seg in report["segments"]}
        matched = []
        final = []
        for track, index in zip(local_worker.TRACKS, indices):
            raw = rows[track]["recognition_original"]
            if not raw["provenance"].get("shared_pair_timing"):
                raise RuntimeError("The packaged worker did not process both voices")
            matched.append(hashlib.sha256(raw["text"].encode()).hexdigest() == references[index])
            final.append(hashlib.sha256(rows[track]["text"].encode()).hexdigest() == references[index])
        print("PAIR", json.dumps(dict(indices=indices, seconds=round(elapsed, 3), initial=matched,
              final=final, worker=footprint(os.getpid()), app=footprint(app_pid))), flush=True)
        if not all(matched):
            raise RuntimeError("Paired text differs from the original Trelis reference")


if __name__ == "__main__":
    check(Path(sys.argv[1]), int(sys.argv[2]))
