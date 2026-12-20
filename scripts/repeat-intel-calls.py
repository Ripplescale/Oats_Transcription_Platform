"""Repeat only the document workload on a fresh Intel Mac preview install.

The ordinary test checks the first draft. Measure the first text visible in
either a draft or a saved row too. A draft can close between two screen polls.
Do not turn a missed check into a passing result.
"""
import json
import os
from pathlib import Path
import platform
import runpy
import subprocess
import sys


TOOLS = Path(__file__).resolve().parent
HELPERS = TOOLS / "recorder-check"


def first_text(views):
    first, draft = {}, {}
    for view in views[:-1]:
        status = view["status"]
        for group in ("live_partials", "segments"):
            for row in status.get(group) or []:
                if row["text"].strip():
                    track = row["source_track"]
                    first.setdefault(track, round(view["at"], 3))
                    if group == "live_partials":
                        draft.setdefault(track, round(view["at"], 3))
    return first, draft


def main():
    if (os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted" or
            sys.platform != "darwin" or platform.machine() != "x86_64"):
        raise SystemExit("Use a disposable Intel Mac")
    temp = Path(os.environ["RUNNER_TEMP"]).resolve()
    base = temp / "oats-recording-test"
    setup = runpy.run_path(str(HELPERS / "run.py"))
    bench = runpy.run_path(str(TOOLS / "qualify-live-call.py"))
    setup["prepare_mac"](base)
    timed = base / "timed"
    timed.mkdir()
    tracks = setup["marked_audio"](timed, bench)
    for name, block in zip(("mic.raw", "far.raw"), tracks):
        (timed / name).write_bytes(block)

    results = []
    for attempt in range(1, 4):
        start = temp / "oats-multitasking"
        target = temp / ("trial-" + str(attempt))
        assert not start.exists() and not target.exists()
        print("Intel attempt", attempt, flush=True)
        trial = subprocess.run([sys.executable, "-I", "-B", HELPERS / "multitasking.py"], timeout=360)
        folder = start / "oats-recording-test/timed"
        views = folder / "generated-views.json"
        report = dict(attempt=attempt, code=trial.returncode)
        if views.is_file():
            first, draft = first_text(setup["read"](views))
            report.update(first_text_s=first, first_draft_s=draft)
            job = folder / "synthetic job"
            status = setup["read"](job / "status.json")
            report["model_load_s"] = round(status["model_startup"]["timing"]["load_seconds"], 3)
            if trial.returncode:
                # Preserve the failure and still collect the independent
                # panel timings, including any slow opening utterances.
                replay = subprocess.run(["node", TOOLS / "qualify-live-panel.cjs", "--generated", "--timed"],
                        env={**os.environ, "RUNNER_TEMP": str(start), "OATS_CALL_SECONDS": "120"}, timeout=90)
                report["replay_code"] = replay.returncode
        results.append(report)
        print("Intel start", json.dumps(report), flush=True)
        if start.is_dir():
            assert start.resolve().parent == target.resolve().parent == temp
            start.rename(target)
    if not all(not r["code"] and len(r.get("first_text_s", {})) == 2 for r in results):
        raise RuntimeError("One or more Intel Mac calls failed a check")


if __name__ == "__main__":
    main()
