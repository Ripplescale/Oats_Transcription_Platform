"""Fast checks of the benchmark itself, independent of the installed speech models."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_live_auto as bench


class LiveAutoTimingTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()

    def test_both_tracks_have_to_match_the_opening_recordings(self):
        def row(track, text, start=0):
            return dict(source_track=track, text=text, start_seconds=start, end_seconds=start + 5,
                        model_id="trelis")

        self.assertFalse(bench.visible([row("microphone", "उम् ..."), row("system", "…")], 5))
        self.assertFalse(bench.visible([row("microphone", "television"), row("system", "कुछ")], 5))
        self.assertFalse(bench.visible([row("system", "television", 5)], 10))
        rows = [row("microphone", "कुछ"), row("system", "Television")]
        self.assertFalse(bench.visible(rows, 4))
        self.assertEqual(bench.visible(rows, 5), {(t, "initial") for t in bench.TRACKS})

    def test_target_includes_capture_and_uses_the_slower_track(self):
        times = {"microphone": {"initial": 9}, "system": {}}
        self.assertIsNone(bench.timing_summary(times)["both_tracks_s"])
        self.assertFalse(bench.timing_summary(times)["both_within_target"])
        times["system"]["initial"] = 10
        self.assertTrue(bench.timing_summary(times)["both_within_target"])
        times["system"]["initial"] = 10.0001
        observed = bench.timing_summary(times)
        self.assertFalse(observed["both_within_target"])
        self.assertEqual(observed["first_track_s"], 9)
        self.assertEqual(observed["both_tracks_s"], 10.0001)

    def test_rejects_wrong_session_and_wrong_worker(self):
        status = self.root / "status.json"
        status.write_text(json.dumps(dict(job_id=self.root.name, session_dir="another session")))
        with self.assertRaisesRegex(RuntimeError, "another job or session"):
            bench.read_status(status, self.root)
        proc = SimpleNamespace(pid=123, poll=lambda: None)
        handoff = self.root / "handoff.json"
        marker = handoff.with_suffix(".ready.json")
        for pid, backend in ((123, "openvino"), (42, "mlx")):
            marker.write_text(json.dumps(dict(pid=pid, backend=backend)))
            with self.assertRaisesRegex(RuntimeError, "different worker"):
                bench.wait_ready(proc, handoff)

    def test_handoff_to_an_idle_process_excludes_its_load_time_only(self):
        worker = self.root / "worker.py"
        worker.write_text("""
import json, os, sys, time
from pathlib import Path
assert sys.argv[3] == "--prewarm-and-wait"
handoff = Path(sys.argv[4])
path = handoff.with_suffix(".ready.tmp")
path.write_text(json.dumps({"pid": os.getpid(), "backend": "mlx"}))
path.replace(handoff.with_suffix(".ready.json"))
for _ in range(500):
    try:
        message = json.loads(handoff.read_text())
        break
    except (FileNotFoundError, PermissionError):
        time.sleep(.01)
assert message == {"config": sys.argv[2], "request": str(handoff.parent / "request.json")}
""", encoding="utf-8")
        config, request = self.root / "runtime.json", self.root / "request.json"
        # A Windows venv's python.exe can be a redirector with its own pid.
        # The macOS interpreter and this standard-library fixture execute directly.
        python = getattr(sys, "_base_executable", sys.executable) if sys.platform == "win32" else sys.executable
        with bench.meeting_worker(python, worker, config, request, True) as (proc, start, load):
            self.assertGreater(load, 0)
            self.assertTrue((self.root / "handoff.json").is_file())
            self.assertEqual(proc.wait(timeout=5), 0)
        with self.assertRaisesRegex(RuntimeError, "fresh worker"):
            with bench.meeting_worker(python, worker, config, request, True):
                self.fail("Accepted an existing handoff")

    def test_a_cold_failure_is_reported_after_collecting_both_trials(self):
        with patch.object(bench, "build_observer"), patch.object(
                bench, "replay", side_effect=[RuntimeError("late Tamil"), None]) as replay:
            with self.assertRaisesRegex(RuntimeError, "cold: late Tamil"):
                bench.run(self.root, self.root)
            self.assertEqual([call.args[-1] for call in replay.call_args_list], [False, True])


if __name__ == "__main__":
    unittest.main()
