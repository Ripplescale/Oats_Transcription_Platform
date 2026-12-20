"""Does the same document work slow down when both channels transcribe?

Compare two pairs on each disposable host. In the control, only the verified
desktop is open. During active minutes, the same desktop stays open and the
packaged worker also receives both generated voices at call speed. No Office
automation, user recordings, documents, global changes or machine RAM limits.
"""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import time

HERE = Path(__file__).resolve()
TOOLS = HERE.parent
HELPERS = TOOLS / "recorder-check"


def document(kind):
    # Use the exact workload from the longer recorder test. It adds one
    # second to its configured period so it covers finalization as well.
    routine = runpy.run_path(str(HELPERS / "multitasking.py"))["document"]
    routine.__globals__["SECONDS"] = 59
    routine(kind)


def main():
    setup = runpy.run_path(str(HELPERS / "run.py"))
    bench = runpy.run_path(str(TOOLS / "qualify-live-call.py"))
    docs = runpy.run_path(str(HELPERS / "multitasking.py"))
    calls = runpy.run_path(str(TOOLS / "compare-call-openings.py"))
    assert calls["ROUNDS"] == 6 and calls["RATE"] == setup["RATE"] == 48000
    base = Path(os.environ["RUNNER_TEMP"]).resolve() / "oats-recording-test"
    root, assets, _ = setup["prepare_windows" if os.name == "nt" else "prepare_mac"](base)
    config = setup["read"](root / "runtime.json")
    assert config["network_inference"] is False and config.get("preview_english_path")
    config["callhome_model"] = str(assets / "resources/callhome/ls_eend_callhome_step.onnx")
    runtime = base / "document-test.json"
    setup["write"](runtime, config)
    raw = setup["marked_audio"](base, bench)
    markers = setup["read"](base / "markers.json")
    assert len(markers) == 6
    env = {**os.environ, "OMP_NUM_THREADS": "1", "MKL_NUM_THREADS": "1",
           "VECLIB_MAXIMUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1"}
    active_first = os.environ["FIRST_TRIAL"] == "speaking"
    order = [active_first, not active_first, not active_first, active_first]
    trials = []
    with ExitStack() as stack:
        desktop = docs["open_window"](stack, setup, root, assets, base)
        for num, active in enumerate(order):
            job = base / f"documents-{num}"
            session = job / "call"
            session.mkdir(parents=True)
            setup["write"](session / "session.json", dict(session_id="synthetic"))
            timeline = session / "timeline.jsonl"
            timeline.touch()
            setup["write"](job / "request.json", dict(job_id=f"docs-{num}", session_dir=str(session),
                            profile="nemotron-20", workflow_role="live-final", language_mode="english"))
            # Stage identical synthetic data before timing in both conditions.
            blocks = calls["packets"](session, raw, 0)
            assert len(blocks) == 60
            trial = dict(number=num+1, active=active, logical_cpus=os.cpu_count())
            with ExitStack() as work:
                tasks = [work.enter_context(setup["started"](
                    [config["python_executable"], "-I", "-B", HERE, kind], cwd=job,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env
                )) for kind in ("sheet", "slides")]
                for child in tasks:
                    assert child.stdout.readline().startswith("ready ")
                for child in tasks:
                    child.stdin.write("start\n")
                    child.stdin.flush()
                if active:
                    trial["speech"] = calls["measure"](setup, bench, base, job, runtime, config,
                                                       timeline, blocks, markers, 0)
                else:
                    time.sleep(60)
                for child in tasks:
                    assert child.wait(timeout=30) == 0
                    step = json.loads(child.stdout.readline())
                    assert step["iterations"] > 5 and 60 <= step["seconds"] < 80
                    step["iterations_per_minute"] = round(60 * step["iterations"] / step["seconds"], 4)
                    trial[step["task"]] = step
                assert desktop.poll() is None and "sheet" in trial and "slides" in trial
                print("Document minute", json.dumps(trial), flush=True)
                trials.append(trial)
    assert len(trials) == 4
    for task in ("sheet", "slides"):
        def average(active):
            return sum(t[task]["iterations_per_minute"] for t in trials if t["active"] == active) / 2
        idle, live = average(False), average(True)
        print("Document rates", json.dumps(dict(task=task, idle=idle, live=live,
              change_pct=round(100 * (live / idle - 1), 1))), flush=True)
    assert all(t["speech"]["first_hits"] == 36 and t["speech"]["first_number_after_quiet_s"]
               is not None for t in trials if t["active"])


if __name__ == "__main__":
    if os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise SystemExit("Use the disposable preview verification hosts")
    if len(sys.argv) == 1:
        main()
    else:
        document(sys.argv[1])
