"""Incremental live call tests. No model, microphone, or external audio needed."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import wave

import numpy as np

from sttbench import live_stream, local_worker as worker
from sttbench.manifest import file_digest, read_json, write_json

RATE = live_stream.RATE


class _Stream:
    def __init__(self):
        self.ready = 0
        self.words = []
        self.finished = False

    def set_option(self, key, value):
        self.option = (key, value)

    def accept_waveform(self, rate, pcm):
        assert rate == RATE and not self.finished
        self.ready += 1
        if abs(pcm).max() > .006:
            self.words.append("left" if pcm.mean() < 0 else "right")

    def input_finished(self):
        assert not self.finished
        self.finished = True


class _Recognizer:
    def __init__(self):
        self.batches = []
        self.streams = []

    def create_stream(self):
        stream = _Stream()
        self.streams.append(stream)
        return stream

    @staticmethod
    def is_ready(stream):
        return stream.ready > 0

    def decode_streams(self, streams):
        self.batches.append(len(streams))
        for stream in streams:
            self.decode_stream(stream)

    @staticmethod
    def decode_stream(stream):
        stream.ready -= 1

    @staticmethod
    def get_result(stream):
        assert not stream.ready
        return " ".join(stream.words)


class StreamingTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.session = self.root / "session"
        self.session.mkdir()
        write_json(self.session / "session.json", {"session_id": "test"})
        self.journal = self.session / "timeline.jsonl"
        self.journal.touch()
        self.job = self.root / "job"
        self.job.mkdir()
        self.request = self.job / "request.json"
        self.args = {"job_id": "call", "session_dir": str(self.session), "language_mode": "english",
                     "profile": "nemotron-20", "workflow_role": "live-final"}
        write_json(self.request, self.args)
        self.config = self.root / "runtime.json"
        entry = {"source_revision": "560ms-int8-2026-06-11"}
        self.runtime = {"models": {"nemotron": {"backend": "sherpa_onnx", "threads": 4,
                                               "languages": {"ja": entry, "de": entry}}},
                        "registry_path": str(Path(__file__).resolve().parents[1] / "models.json")}
        write_json(self.config, self.runtime)
        self.model = _Recognizer()
        self.loaded = 0

        def create(**kwargs):
            self.loaded += 1
            self.assertEqual(kwargs["provider"], "cpu")
            self.assertIn(kwargs["num_threads"], [1, 2])
            self.assertEqual(kwargs["model_type"], "nemo_transducer")
            return self.model

        fake = SimpleNamespace(OnlineRecognizer=SimpleNamespace(from_transducer=create))
        for ctx in [patch.dict("sys.modules", {"sherpa_onnx": fake}),
                    patch.object(live_stream.importlib.metadata, "version", return_value=live_stream.VERSION),
                    patch.object(live_stream, "verify_assets", return_value={"files": {}}),
                    patch.object(worker, "disable_network"), patch.object(worker, "parent_alive", return_value=True)]:
            ctx.start()
            self.addCleanup(ctx.stop)

    def append(self, *rows):
        with self.journal.open("a", encoding="utf-8") as out:
            for row in rows:
                out.write(json.dumps(row) + "\n")

    def chunk(self, name, seq, level=800, samples=RATE, start=None):
        path = self.session / f"{name}-{seq}.wav"
        with wave.open(str(path), "wb") as dest:
            dest.setparams((1, 2, RATE, 0, "NONE", ""))
            dest.writeframes(np.full(samples, level, dtype="<i2").tobytes())
        start = seq if start is None else start
        self.append({"kind": "audio_chunk", "sequence": seq, "file": path.name, "track": name,
                     "sample_count": samples, "sample_rate": RATE, "sha256": file_digest(path),
                     "start_seconds": start, "end_seconds": start + samples / RATE})
        return path

    def finalize(self, duration):
        self.append({"kind": "capture_stopped", "at_seconds": duration}, {"kind": "capture_finalized"})

    def process(self, wait=None, expected="complete", now=None):
        # Intercept only the worker's wait for audio. The manifest writer
        # also uses time.sleep to retry a busy Windows file at Stop.
        clock = SimpleNamespace(monotonic=now or worker.time.monotonic, sleep=wait or self.unexpected_wait)
        with patch.object(worker, "time", clock):
            result = worker.run(self.config, self.request)
        self.assertEqual(result["state"], expected, result.get("error"))
        self.assertNotIn("live_partials", read_json(self.job / "status.json"))
        return result

    def unexpected_wait(self, seconds):
        self.fail("Worker waited for more audio after finalization")

    def test_48khz_streaming_filter_preserves_timing_and_rejects_aliasing(self):
        from scipy.signal import resample_poly
        rng = np.random.default_rng(84)
        for count in (1, 2, 30, 61, 47999, 48000, 48101):
            audio = rng.uniform(-1, 1, count).astype(np.float32)
            np.testing.assert_allclose(live_stream.decimate_48k(audio),
                                       resample_poly(audio, 1, 3), rtol=0, atol=1e-6)
        tone = np.sin(np.arange(48000) * 2 * np.pi * 14000 / 48000)
        self.assertLess(np.max(np.abs(live_stream.decimate_48k(tone)[20:-20])), .003)

    def test_44100_live_matches_polyphase_at_boundaries_and_on_quiet_audio(self):
        from scipy.signal import resample_poly
        rng = np.random.default_rng(73)
        for count in list(range(60)) + [159, 160, 439, 440, 441, 442, 4409, 4410, 4411,
                                         22050, 44099, 44100, 44101, 88200]:
            pcm = rng.integers(-32768, 32768, count, dtype=np.int16).astype(np.float32) / 32768
            actual = live_stream.resample_44100(pcm)
            expected = resample_poly(pcm, 160, 441)
            self.assertEqual(len(actual), (count * RATE + 44099) // 44100)
            self.assertEqual(actual.dtype, np.float32)
            np.testing.assert_allclose(actual, expected, rtol=0, atol=1e-6)
            # Allow at most one quantization step for platform rounding.
            self.assertTrue(np.all(np.abs(np.rint(actual * 32768) - np.rint(expected * 32768)) <= 1))
        for volume in (0, .0001, .6):
            source = (volume * np.sin(np.arange(44100) * 2 * np.pi * 960 / 44100)).astype(np.float32)
            np.testing.assert_allclose(live_stream.resample_44100(source), resample_poly(source, 160, 441),
                                       rtol=0, atol=1e-6)
        ultrasonic = np.sin(np.arange(44100) * 2 * np.pi * 14000 / 44100).astype(np.float32)
        self.assertLess(np.max(np.abs(live_stream.resample_44100(ultrasonic)[20:-20])), .003)

    def test_live_44100_joins_adjacent_chunks_without_scipy(self):
        from scipy.signal import resample_poly
        pcm = np.random.default_rng(9).integers(-32768, 32768, 44100, dtype=np.int16)
        rows = []
        for seq, (start, end) in enumerate(((0, 13717), (13717, 44100))):
            path = self.session / f"part-{seq}.wav"
            with wave.open(str(path), "wb") as dest:
                dest.setparams((1, 2, 44100, 0, "NONE", ""))
                dest.writeframes(pcm[start:end].astype("<i2").tobytes())
            rows.append(dict(file=path.name, start_seconds=start / 44100, end_seconds=end / 44100,
                             sample_rate=44100, sample_count=end-start, sha256=file_digest(path), sequence=seq))
        expected = resample_poly(pcm.astype(np.float32) / 32768, 160, 441)
        with patch.dict("sys.modules", {"scipy.signal": None}):
            result, covered, bindings, overlaps = worker.window_pcm(self.session, rows, 0., 1., live=True)
        np.testing.assert_allclose(result, expected, rtol=0, atol=1e-6)
        self.assertTrue(covered.all())
        self.assertEqual(overlaps, 0)
        self.assertEqual([r["sequence"] for r in bindings], [0, 1])

    def test_language_prompts_and_fixed_versions(self):
        for language, prompt in [("english", "en-US"), ("hindi", "hi-IN"), ("hinglish", "auto"), ("de", "de-DE")]:
            args = {**self.args, "language_mode": language}
            self.assertTrue(worker.streaming_request(self.runtime, args))
            spec, runtime = worker.job_model(self.runtime, args)
            self.assertEqual(spec["language_prompts"][language], prompt)
            self.assertNotIn("languages", runtime)
            self.assertFalse(worker.streaming_request(self.runtime, {**args, "workflow_role": "final"}))
        self.runtime["models"]["nemotron"]["languages"]["ja"]["source_revision"] = "unknown"
        self.assertFalse(worker.streaming_request(self.runtime, self.args))
        with self.assertRaisesRegex(ValueError, "does not serve"):
            worker.job_model(self.runtime, self.args)

    def test_shared_pack_keeps_trelis_modes_and_platform_streaming_defaults(self):
        models = {**self.runtime["models"], "trelis": {"backend": "openvino", "device": "GPU"}}
        full = {**self.runtime, "models": models}
        japanese = {**self.args, "language_mode": "ja"}
        with patch.object(worker.sys, "platform", "win32"):
            for language in ("english", "hindi", "hinglish", "ja"):
                args = {**self.args, "language_mode": language}
                self.assertFalse(worker.streaming_request(full, args))
                self.assertTrue(worker.streaming_request(self.runtime, args))
            spec, options = worker.job_model(full, japanese)
            self.assertEqual(spec["decoding"]["language"], "ja")
            self.assertEqual(options["threads"], 4)
            with self.assertRaisesRegex(ValueError, "does not serve"):
                worker.job_model(full, self.args)
            spec, options = worker.job_model(full, {**self.args, "profile": "trelis-auto"})
            self.assertEqual((spec["id"], options["backend"]), ("trelis", "openvino"))
        models["trelis"] = {"backend": "mlx", "device": "gpu"}
        with patch.object(worker.sys, "platform", "darwin"):
            self.assertTrue(worker.streaming_request(full, japanese))
            self.assertTrue(worker.streaming_request(full, self.args))
            for language in ("hindi", "hinglish"):
                args = {**self.args, "language_mode": language}
                self.assertFalse(worker.streaming_request(full, args))
                self.assertTrue(worker.streaming_request(self.runtime, args))
                spec, options = worker.job_model(full, {**args, "profile": "trelis-auto"})
                self.assertEqual((spec["id"], options["backend"]), ("trelis", "mlx"))
            self.assertFalse(worker.streaming_request(full, {**japanese, "workflow_role": "final"}))

    def test_quiet_speech_gain_is_bounded_and_does_not_amplify_noise(self):
        check = live_stream.QuietSpeech({"model_path": "test-only"})
        signal = np.zeros(RATE, dtype=np.float32)
        signal[::16] = .0025
        original = signal.copy()
        with patch.object(check, "speech", return_value=False):
            quiet, gain = check.boost(signal)
            self.assertEqual(gain, 1)
            self.assertIs(quiet, signal)
        with patch.object(check, "speech", return_value=True):
            louder, gain = check.boost(signal)
            self.assertEqual(gain, 20)
            np.testing.assert_array_equal(signal, original)
            np.testing.assert_allclose(louder, signal * 20)
            for raw in [np.zeros(RATE, dtype=np.float32), signal * 100, signal * .04]:
                self.assertEqual(check.boost(raw)[1], 1)
        self.assertEqual(check.boost(signal)[1], 1)

    def test_volume_assist_never_changes_the_committed_wav(self):
        original = self.chunk("microphone", 0, samples=RATE, level=80)
        self.finalize(1)
        self.runtime["speech_gate"] = {"model_path": "test-only"}
        write_json(self.config, self.runtime)
        with patch.object(live_stream.QuietSpeech, "speech", return_value=True):
            result = self.process()
        segment = result["segments"][0]
        self.assertEqual(segment["text"], "right")
        self.assertGreater(segment["audio_provenance"]["recognition_gain"]["maximum"], 1)
        self.assertEqual((self.job / "windows" / "microphone-0.wav").read_bytes(), original.read_bytes())

    def test_verified_faint_words_survive_the_microphone_volume_gate(self):
        track = live_stream.Track("microphone", 0.)
        signal = np.zeros(RATE, dtype=np.float32)
        signal[::80] = .002
        decoder = SimpleNamespace(quiet=live_stream.QuietSpeech({"model_path": "test-only"}),
                                  create_stream=_Stream)
        with patch.object(decoder.quiet, "speech", return_value=True):
            track.feed(decoder, 1., (signal, np.ones(RATE, dtype=bool), [], 0))
        track.text = "brief"
        self.assertEqual(track.visible_text(), "brief")
        self.assertGreater(track.active, 0)
        self.assertLess(track.trailing, RATE * .1)

    def test_preview_english_is_opt_in_and_never_changes_saved_versions(self):
        from sttbench import live_english
        runtime = {**self.runtime, "preview_english_path": str(self.root)}
        spec, options = worker.job_model(runtime, self.args)
        self.assertEqual(spec["id"], "zipformer")
        self.assertEqual(options["threads"], 1)
        self.assertEqual(spec["decoding"]["method"], "modified_beam_search")
        self.assertEqual(spec["decoding"]["max_active_paths"], 4)
        self.assertEqual(options["sha256"], live_english.HASHES)
        self.assertEqual(worker.job_model(runtime, {**self.args, "language_mode": "hindi"})[0]["id"], "nemotron")
        self.assertEqual(worker.job_model(runtime, {**self.args, "language_mode": "de",
                                                    "workflow_role": "final"})[0]["id"], "nemotron")
        with self.assertRaises((FileNotFoundError, ValueError)):
            live_english.verify(self.root)

    def test_catch_up_restores_only_the_busy_decode_thread(self):
        levels = []
        def change(level):
            levels.append(level)
            return True
        with patch.object(live_stream, "_windows_call_thread", return_value=change) as available:
            with live_stream.catch_up(False):
                available.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, "decoder stopped"):
                with live_stream.catch_up(True):
                    self.assertEqual(levels, [1])
                    raise RuntimeError("decoder stopped")
            self.assertEqual(levels, [1, 0])
            with live_stream.catch_up(True):
                self.assertEqual(levels[-1], 1)
        self.assertEqual(levels, [1, 0, 1, 0])

    def test_catch_up_is_optional_when_windows_disallows_it(self):
        for action in (None, lambda level: False, OSError("scheduling disabled")):
            with patch.object(live_stream, "_windows_call_thread", return_value=action,
                              side_effect=action if isinstance(action, OSError) else None):
                with live_stream.catch_up(True):
                    pass

    def test_catch_up_helps_with_the_next_packet_after_a_queue(self):
        for index in range(3):
            for name in worker.TRACKS:
                self.chunk(name, index)
        levels = []
        def change(level):
            levels.append(level)
            return True
        def finish(_):
            self.finalize(3)
        with patch.object(live_stream, "_windows_call_thread", return_value=change):
            result = self.process(finish, now=lambda: 10.)
        self.assertEqual(levels, [1, 0] * 3)
        self.assertEqual(result["cursors"], dict.fromkeys(worker.TRACKS, 3))
        self.assertEqual(self.loaded, 1)

    def test_overdue_audio_restores_priority_before_idle_and_finalization(self):
        for n in range(4):
            for name in worker.TRACKS:
                self.chunk(name, n, 0 if n == 1 else 800)
        import threading
        priority = threading.local()
        priority.value = 0
        reads, updates, saves = [], [], []
        def change(level):
            self.assertNotEqual(priority.value, level)
            priority.value = level
            return True
        fetch, write = worker.window_pcm, worker.write_json
        def observe_audio(*args, **kwargs):
            reads.append(priority.value)
            return fetch(*args, **kwargs)
        def observe_save(path, value):
            if path.name == "live-progress.json":
                updates.append(getattr(priority, 'value', 0))
            elif value.get("segments"):
                saves.append((value["state"], priority.value))
            return write(path, value)
        def finish(_):
            self.assertEqual(priority.value, 0)
            self.finalize(4)
        with patch.object(live_stream, "_windows_call_thread", return_value=change), \
             patch.object(worker, "window_pcm", observe_audio), patch.object(worker, "write_json", observe_save):
            status = self.process(finish)
        self.assertEqual(priority.value, 0)
        self.assertEqual(reads, [0]*8)
        self.assertTrue(updates)
        self.assertTrue(all(p == 0 for p in updates))
        self.assertIn(("running", 0), saves)
        self.assertEqual(saves[-1], ("complete", 0))
        self.assertEqual(status["cursors"], dict.fromkeys(worker.TRACKS, 4))

    def test_overdue_hint_expires_four_seconds_after_the_queue(self):
        self.chunk("system", 0)
        self.chunk("system", 1)
        levels = []
        current = 20.
        def offer(_):
            nonlocal current
            if current == 20.:
                self.assertEqual(levels, [1, 0, 1, 0])
                current += 4.
                self.chunk("system", 2)
            else:
                self.finalize(3)
        def change(level):
            levels.append(level)
            return True
        with patch.object(live_stream, "_windows_call_thread", return_value=change):
            status = self.process(offer, now=lambda: current)
        self.assertEqual(status["cursors"]["system"], 3)
        self.assertEqual(levels, [1, 0, 1, 0])

    def test_overdue_audio_does_not_boost_an_existing_saved_recording(self):
        for n in range(5):
            self.chunk("system", n)
        self.finalize(5)
        with patch.object(live_stream, "_windows_call_thread") as setter:
            status = self.process()
        setter.assert_not_called()
        self.assertEqual(status["cursors"]["system"], 5)

    def test_overdue_audio_continues_catching_up_on_stop(self):
        self.chunk("system", 0)
        levels = []
        def publish(_):
            for n in range(1, 5):
                self.chunk("system", n)
            self.finalize(5)
        def change(level):
            levels.append(level)
            return True
        with patch.object(live_stream, "_windows_call_thread", return_value=change):
            status = self.process(publish)
        self.assertEqual(levels, [1, 0] * 3)
        self.assertEqual(status["cursors"]["system"], 5)

    def test_overdue_drafts_use_one_write_and_retry_the_latest(self):
        import threading
        started = threading.Event()
        release = threading.Event()
        attempts = []
        path = self.job / "live-progress.json"
        drafts = worker._LiveDrafts(path)
        def busy(target, data):
            self.assertEqual(target, path)
            attempts.append(data["position"])
            if len(attempts) == 1:
                started.set()
                self.assertTrue(release.wait(timeout=10))
                return False
            return True
        with patch.object(worker, "_WINDOWS_SNAPSHOTS", True), patch.object(worker, "write_json", busy):
            try:
                self.assertTrue(drafts.ready(True))
                drafts.send({"position": 1}, True)
                self.assertTrue(started.wait(timeout=10))
                for _ in range(100):
                    self.assertFalse(drafts.ready(True))
                self.assertEqual(attempts, [1])
                release.set()
                self.assertFalse(drafts.writing.result(timeout=10))
                self.assertTrue(drafts.ready(False))
                drafts.send({"position": 101}, False)
            finally:
                release.set()
                drafts.close()
        self.assertEqual(attempts, [1, 101])

    def test_overdue_draft_retry_while_quiet(self):
        path = self.job / "live-progress.json"
        drafts = worker._LiveDrafts(path)
        with patch.object(worker, "_WINDOWS_SNAPSHOTS", True), \
             patch.object(worker, "write_json", side_effect=[False, True]) as publish:
            try:
                self.assertTrue(drafts.ready(True))
                drafts.send({"position": 5}, True)
                self.assertFalse(drafts.writing.result(timeout=10))
                self.assertTrue(drafts.ready(False))
                drafts.send({"position": 5}, False)
                self.assertTrue(drafts.writing.result(timeout=10))
                self.assertFalse(drafts.ready(False))
                self.assertEqual(publish.call_count, 2)
            finally:
                drafts.close()

    def test_overdue_disk_error_surfaces_before_the_next_draft(self):
        path = self.job / "live-progress.json"
        drafts = worker._LiveDrafts(path)
        with patch.object(worker, "_WINDOWS_SNAPSHOTS", True), \
             patch.object(worker, "write_json", side_effect=OSError("disk full")) as publish:
            try:
                self.assertTrue(drafts.ready(True))
                drafts.send({"position": 5}, True)
                self.assertIsInstance(drafts.writing.exception(timeout=10), OSError)
                with self.assertRaisesRegex(OSError, "disk full"):
                    drafts.ready(True)
                self.assertEqual(publish.call_count, 1)
            finally:
                drafts.close()

    def test_overdue_draft_failure_is_reported_on_close(self):
        drafts = worker._LiveDrafts(self.job / "live-progress.json")
        with patch.object(worker, "_WINDOWS_SNAPSHOTS", True), \
             patch.object(worker, "write_json", side_effect=OSError("disk full")):
            self.assertTrue(drafts.ready(True))
            drafts.send({"position": 1}, True)
            with self.assertRaisesRegex(OSError, "disk full"):
                drafts.close()

    def test_overdue_slow_draft_never_holds_up_finished_speech(self):
        import threading
        for i in range(6):
            for track in worker.TRACKS:
                self.chunk(track, i)
        started, release = threading.Event(), threading.Event()
        published = []
        original = worker.write_json
        def hold(path, data):
            if path.name == "live-progress.json":
                published.append(data["processed_audio_seconds"])
                started.set()
                if not release.wait(timeout=20):
                    raise AssertionError("Live transcription blocked on draft")
            return original(path, data)
        def stop(_):
            self.assertTrue(started.wait(timeout=10))
            self.assertEqual(len(self.model.streams), 2)
            self.assertTrue(all(len(s.words) == 6 for s in self.model.streams))
            self.assertEqual(published, [1])
            self.finalize(6)
            release.set()
        with patch.object(worker, "_WINDOWS_SNAPSHOTS", True), patch.object(worker, "write_json", hold):
            try:
                status = self.process(stop)
            finally:
                release.set()
        self.assertEqual(status["cursors"], dict.fromkeys(worker.TRACKS, 6))
        self.assertEqual(read_json(self.job / "status.json"), status)
        self.assertEqual([len(s["text"].split()) for s in status["segments"]], [6, 6])

    def test_final_file_retry_does_not_wait_for_more_audio(self):
        self.finalize(0)
        attempts = 0
        replace = Path.replace
        def publish(source, target):
            nonlocal attempts
            if target.name == "status.json" and read_json(source).get("state") == "complete":
                attempts += 1
                if attempts == 1:
                    busy = PermissionError("brief reader conflict at Stop")
                    busy.winerror = 5
                    raise busy
            return replace(source, target)
        with patch.object(worker, "_WINDOWS_SNAPSHOTS", True), patch.object(Path, "replace", publish):
            status = self.process()
        self.assertGreaterEqual(attempts, 2)
        self.assertEqual(read_json(self.job / "status.json"), status)

    def test_busy_snapshot_never_stops_the_decoder(self):
        for i in range(22):
            for name in worker.TRACKS:
                self.chunk(name, i, 0 if i == 1 else 800)
        self.finalize(22)
        replace = Path.replace
        blocks = {"status.json": 14, "live-progress.json": 3}
        status_path = self.job / "status.json"
        latest = self.job / "live-progress.json"

        def publish(source, target):
            name = target.name
            if name == "status.json":
                data = read_json(source)
                eligible = data["state"] == "running" and data["segments"]
            else:
                eligible = name == "live-progress.json" and not blocks["status.json"]
            if eligible and blocks[name]:
                if name == "status.json":
                    # The old snapshot is valid for the entire conflict.
                    self.assertEqual(read_json(status_path)["segments"], [])
                blocks[name] -= 1
                exc = PermissionError("reader is using this snapshot")
                exc.winerror = 5 if name == "status.json" else 32
                raise exc
            return replace(source, target)

        with patch.object(worker, "_WINDOWS_SNAPSHOTS", True), patch.object(Path, "replace", publish):
            status = self.process()
        self.assertEqual(sum(blocks.values()), 0)
        self.assertEqual(read_json(status_path), status)
        self.assertGreaterEqual(read_json(latest)["processed_audio_seconds"], 20)
        for track in worker.TRACKS:
            rows = [row for row in status["segments"] if row["source_track"] == track]
            self.assertEqual(status["cursors"][track], 22)
            self.assertEqual([(s["start_seconds"], s["end_seconds"]) for s in rows], [(0, 2), (2, 22)])
            self.assertEqual(sum(len(row["text"].split()) for row in rows), 21)

    def test_stop_still_requires_a_durable_history(self):
        path = self.job / "status.json"
        write_json(path, {"state": "running"})
        failure = PermissionError("busy")
        failure.winerror = 5
        terminal = {"stream_id": "ours", "phase": "complete", "state": "complete"}
        real = Path.replace
        interrupted = 0

        def retry(source, target):
            nonlocal interrupted
            if interrupted < 14:
                interrupted += 1
                raise failure
            return real(source, target)

        with patch.object(worker, "_WINDOWS_SNAPSHOTS", True), patch.object(worker.time, "sleep"):
            with patch.object(Path, "replace", retry):
                self.assertTrue(worker.write_json(path, terminal))
            self.assertEqual(interrupted, 14)
            self.assertEqual(read_json(path), terminal)
            with patch.object(Path, "replace", side_effect=failure):
                with self.assertRaises(PermissionError):
                    worker.write_json(path, {**terminal, "state": "failed"})
            self.assertEqual(read_json(path), terminal)
            with patch.object(Path, "replace", side_effect=OSError("disk full")):
                with self.assertRaisesRegex(OSError, "disk full"):
                    worker.write_json(self.job / "live-progress.json", {})

    @unittest.skipUnless(worker.sys.platform == "win32", "Windows file sharing")
    def test_windows_keeps_old_snapshot_until_reader_closes(self):
        path = self.job / "status.json"
        write_json(path, {"version": 2})
        live = {"stream_id": "ours", "phase": "streaming", "state": "running"}
        with path.open("rb") as original:
            self.assertEqual(json.load(original), {"version": 2})
            self.assertFalse(worker.write_json(path, live))
            self.assertEqual(read_json(path), {"version": 2})
        self.assertTrue(worker.write_json(path, live))
        self.assertEqual(read_json(path), live)

    def test_shared_model_and_separate_live_and_durable_words(self):
        for i in range(2):
            self.chunk("microphone", i, 800)
            self.chunk("system", i, -900)
        def wait(_):
            progress = read_json(self.job / "live-progress.json")
            status = read_json(self.job / "status.json")
            self.assertEqual(progress["stream_id"], status["stream_id"])
            self.assertEqual(progress["segments_revision"], status["segments_revision"])
            self.assertEqual(status["segments"], [])
            self.assertEqual({s["text"] for s in progress["live_partials"]}, {"left left", "right right"})
            self.assertTrue(all(s["provisional"] for s in progress["live_partials"]))
            self.finalize(2)
        result = self.process(wait)
        self.assertEqual(self.loaded, 1)
        self.assertEqual(len(self.model.streams), 2)
        self.assertTrue(self.model.batches)
        self.assertTrue(all(s.finished and s.option == ("language", "en-US") for s in self.model.streams))
        self.assertEqual(result["cursors"], {"microphone": 2, "system": 2})
        self.assertEqual(result["backlog_seconds"], 0)
        for segment in result["segments"]:
            name = segment["source_track"]
            self.assertNotIn("provisional", segment)
            self.assertEqual(segment["text"], "left left" if name == "system" else "right right")
            path = self.job / "windows" / f"{name}-0.wav"
            self.assertEqual(segment["audio_provenance"]["audio_sha256"], file_digest(path))
            self.assertEqual(len(segment["audio_provenance"]["source_chunks"]), 2)
            with wave.open(str(path)) as wav:
                self.assertEqual(wav.getnframes(), RATE * 2)

    def test_resume_replays_only_open_words_with_a_fresh_stream(self):
        self.chunk("microphone", 0)
        self.chunk("microphone", 1, 0)
        self.chunk("microphone", 2, -900)
        first = self.process(lambda _: (self.job / "stop.request").touch(), "stopped")
        self.assertEqual(first["cursors"], {"microphone": 2})
        self.assertEqual(len(first["segments"]), 1)
        self.assertEqual(first["segments"][0]["text"], "right")
        (self.job / "stop.request").rename(self.job / "handled-stop")
        self.chunk("microphone", 3, -900, RATE // 2)
        self.finalize(3.5)
        second = self.process()
        self.assertNotEqual(first["stream_id"], second["stream_id"])
        self.assertEqual(first["segments"][0], second["segments"][0])
        self.assertEqual([row["text"] for row in second["segments"]], ["right", "left left"])
        self.assertEqual(second["cursors"], {"microphone": 3.5})
        self.assertEqual(len({s["id"] for s in second["segments"]}), 2)

    def test_nonstop_speech_is_bounded_and_saves_short_tail(self):
        for seq in range(21):
            self.chunk("system", seq)
        self.finalize(21)
        result = self.process()
        self.assertEqual([(s["start_seconds"], s["end_seconds"]) for s in result["segments"]], [(0, 20), (20, 21)])
        self.assertEqual(sum(len(s["text"].split()) for s in result["segments"]), 21)

    def test_silence_gaps_and_corrupt_audio(self):
        self.chunk("microphone", 0, 0)
        self.chunk("microphone", 1, 0, start=2)
        self.finalize(3)
        result = self.process()
        self.assertFalse(self.model.streams)
        self.assertEqual(result["segments"][0]["text"], "")
        self.assertEqual(result["segments"][0]["audio_provenance"]["uncovered_seconds"], 1)

    def test_integrity_failure_never_slips_into_the_final_transcript(self):
        self.chunk("system", 0).write_bytes(b"wrong")
        self.finalize(1)
        result = self.process(expected="failed")
        self.assertIn("digest", result["error"])
        self.assertFalse(result["segments"])

    def test_empty_recording(self):
        self.finalize(0)
        self.assertEqual(self.process()["segments"], [])
