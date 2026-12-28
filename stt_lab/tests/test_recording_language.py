"""Recording-language probes use only committed source audio."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import wave

import numpy as np
from sttbench import recording_language as detector


class DetectorTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.journal = self.root / "timeline.jsonl"
        self.journal.touch()
        self.asset = self.root / "fake.onnx"
        self.asset.touch()
        self.config = {"speech_gate": {"model_path": str(self.asset)},
                       "language_detection": {"model_path": str(self.asset), "labels_path": str(self.asset)}}

    def audio(self, track="system", value=1024, sequence=0, start=0, seconds=4):
        path = self.root / f"{track}-{sequence}.wav"
        count = round(seconds * 16000)
        with wave.open(str(path), "wb") as out:
            out.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            out.writeframes(np.full(count, value, dtype="<i2").tobytes())
        row = {"kind": "audio_chunk", "track": track, "sequence": sequence, "sample_rate": 16000,
               "sample_count": count, "start_seconds": start, "end_seconds": start + seconds, "file": path.name,
               "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        with self.journal.open("a", encoding="utf-8") as out:
            out.write(json.dumps(row) + "\n")
        return path

    def probe(self, scores, predictions=()):
        with (patch.object(detector, "verify"), patch.object(detector, "_load_session", return_value=(None, "", "")),
              patch.object(detector, "_probabilities", return_value=scores),
              patch.object(detector, "classifier", return_value=object()),
              patch.object(detector, "classify", side_effect=predictions) as infer):
            return detector.detect(self.config, self.root, lambda: None), infer.call_count

    def test_requires_committed_audio_and_two_seconds_of_positive_vad(self):
        self.journal.write_text('{"kind":"audio_chunk"', encoding="utf-8")
        self.assertEqual(self.probe([])[0], detector.unresolved("insufficient_speech"))
        self.journal.write_text("", encoding="utf-8")
        self.audio()
        for scores in ([.49] * 125, [.95] * 60 + [.05] * 65):
            self.assertEqual(self.probe(scores), (detector.unresolved("insufficient_speech"), 0))
        self.audio("microphone", value=0)
        positive = {"state": "detected", "language": "de", "confidence": .95, "margin": .9, "voiced_seconds": 4}
        self.assertEqual(self.probe([.9] * 125, [positive]), (positive, 1))

    def test_conflicting_tracks_and_unmasked_language_scores(self):
        self.audio()
        self.audio("microphone", value=-1024)
        choices = [{"state": "detected", "language": language, "confidence": .95,
                    "margin": .90, "voiced_seconds": 4} for language in ("ja", "ta")]
        self.assertEqual(self.probe([.9] * 125, choices), (detector.unresolved("conflicting_languages"), 2))
        model = Mock()
        signal = np.ones(32000, dtype=np.float32)
        model.run.return_value = (np.array([[0., 7.]]),)
        result = detector.classify((model, ["fr", "no"]), signal, 2)
        self.assertEqual(result["language"], "no")
        self.assertGreater(result["confidence"], .9)
        model.run.return_value = (np.array([[0., .3]]),)
        self.assertEqual(detector.classify((model, ["fr", "no"]), signal, 2), detector.unresolved("low_confidence"))

    def test_missing_assets_corrupted_audio_and_cancellation(self):
        wav = self.audio()
        with self.assertRaisesRegex(detector.ProbeFailure, "assets_missing"):
            detector.detect({}, self.root, lambda: None)
        with self.assertRaisesRegex(detector.ProbeFailure, "assets_invalid"):
            detector.detect(self.config, self.root, lambda: None)
        wav.write_bytes(b"changed committed audio")
        with self.assertRaisesRegex(detector.ProbeFailure, "invalid_audio"):
            self.probe([.9] * 125)
        with self.assertRaisesRegex(detector.ProbeFailure, "cancelled"):
            detector.detect(self.config, self.root, Mock(side_effect=detector.ProbeFailure("cancelled")))

    def test_scan_is_bounded_and_samples_beyond_a_silent_introduction(self):
        windows = detector.scan_windows(3600)
        self.assertEqual(len(windows), 3)
        self.assertEqual(windows[0][0], 0)
        self.assertEqual(windows[-1][1], 3600)
        self.assertTrue(all(end - start <= detector.WINDOW_SECONDS for start, end in windows))


    def request(self, request_id, cursor, **options):
        return json.dumps({"id": request_id, "session": str(self.root),
                           "cursor_seconds": cursor, **options})

    def test_server_reuses_models_and_classifies_disjoint_committed_speech(self):
        responses = []
        first = self.audio(seconds=12)
        model = Mock()
        model.run.side_effect = [(np.array([[7., 0.]]),), (np.array([[0., 7.]]),)]

        def requests():
            self.assertEqual(responses, [{"state": "ready"}])
            yield self.request("first", 0)
            self.assertEqual(responses[-1]["language"], "hi")
            cursor = responses[-1]["next_cursor_seconds"]
            # Only fresh chunks may be read or counted on a later probe.
            first.write_bytes(b"older evidence is no longer readable")
            self.audio(sequence=1, start=12, seconds=4)
            yield self.request("second", cursor)
            yield self.request("caught-up", responses[-1]["next_cursor_seconds"])

        def scores(vad, signal, gain, interface):
            return [.99] * ((len(signal) + 511) // 512)

        with (patch.object(detector, "verify"), patch.object(detector, "_load_session", return_value=(None, "", "")) as vad,
              patch.object(detector, "classifier", return_value=(model, ["hi", "fr"])) as ambernet,
              patch.object(detector, "_probabilities", side_effect=scores)):
            detector.serve(self.config, requests(), responses.append)
        self.assertEqual((vad.call_count, ambernet.call_count, model.run.call_count), (1, 1, 2))
        self.assertEqual([(row["id"], row["start_seconds"], row["end_seconds"], row["next_cursor_seconds"])
                          for row in responses[1:]],
                         [("first", 0, 12, 12), ("second", 12, 16, 16), ("caught-up", 16, 16, 16)])
        self.assertEqual(responses[2]["language"], "fr")
        self.assertEqual(responses[2]["voiced_seconds"], 4)
        self.assertEqual(responses[3]["reason"], "insufficient_speech")

    def test_early_confirmation_requires_matching_dense_speech_and_stricter_confidence(self):
        match = dict(state="detected", language="hi", confidence=.99, margin=.97,
                     start_seconds=5, end_seconds=8, next_cursor_seconds=8, voiced_seconds=2.9)
        for language in ("hi", "en", "es", "ta"):
            target = "hinglish" if language in ("hi", "en") else language
            raw = dict(match, language=language)
            self.assertEqual(detector.early_confirmation(raw, 5, target), raw)
        for change in (dict(confidence=.989), dict(margin=.699), dict(voiced_seconds=2.69),
                       dict(next_cursor_seconds=7.99), dict(language="gu")):
            held = detector.early_confirmation(dict(match, **change), 5, "hinglish")
            self.assertEqual(held["state"], "unresolved")
            self.assertEqual(held["next_cursor_seconds"], 5)
            self.assertNotIn("language", held)
        self.assertEqual(detector.early_confirmation(match, 5, "gu")["reason"], "conflicting_languages")

    def test_short_ambiguous_confirmation_waits_for_normal_window(self):
        # A public Odia clip produced a false Assamese pair at the lower threshold.
        raw = dict(state="detected", language="as", confidence=.98744, margin=.98117,
                   start_seconds=4.256, end_seconds=7, next_cursor_seconds=7, voiced_seconds=2.68)
        held = detector.early_confirmation(raw, 4, "as")
        self.assertEqual((held["state"], held["next_cursor_seconds"]), ("unresolved", 4))

    def test_early_probe_abstains_then_uses_full_audio_once(self):
        self.audio(seconds=3)
        models = None, "", Mock()
        weak = dict(state="detected", language="ta", confidence=.96, margin=.94, voiced_seconds=3)
        with (patch.object(detector, "_probabilities", return_value=[1.] * 190),
              patch.object(detector, "classify", return_value=weak) as classify):
            held = detector.handle_request(self.request("early", 0, early_confirmation="ta"), models)
            self.assertEqual((held["state"], held["next_cursor_seconds"]), ("unresolved", 0))
            self.audio(sequence=1, start=3, seconds=3)
            full = detector.handle_request(self.request("normal", 0), models)
            self.assertEqual((full["language"], full["next_cursor_seconds"]), ("ta", 6))
            self.assertEqual([len(c.args[1]) for c in classify.call_args_list], [48000, 96000])

    def test_early_conflicting_tracks_and_silence_do_not_advance(self):
        self.audio(seconds=3)
        self.audio("microphone", seconds=3)
        request = self.request("early", 0, early_confirmation="ta")
        good = dict(state="detected", confidence=.99, margin=.97, voiced_seconds=3)
        with (patch.object(detector, "_probabilities", return_value=[1.] * 94),
              patch.object(detector, "classify", side_effect=[dict(good, language=x) for x in ("ta", "gu")])):
            conflict = detector.handle_request(request, (None, "", Mock()))
            self.assertEqual((conflict["reason"], conflict["next_cursor_seconds"]), ("conflicting_languages", 0))
        with patch.object(detector, "_probabilities", return_value=[0.] * 94):
            silent = detector.handle_request(request, (None, "", Mock()))
            self.assertEqual((silent["state"], silent["next_cursor_seconds"]), ("unresolved", 0))

    def test_late_early_request_keeps_normal_full_window_rules(self):
        self.audio(seconds=5)
        models = None, "", Mock()
        result = dict(state="detected", language="gu", confidence=.96, margin=.94, voiced_seconds=4)
        with (patch.object(detector, "_probabilities", return_value=[1.] * 157),
              patch.object(detector, "classify", return_value=result)):
            full = detector.handle_request(self.request("late", 0, early_confirmation="ta"), models)
            self.assertEqual((full["language"], full["next_cursor_seconds"]), ("gu", 5))
        for invalid in (1, "", True, []):
            raw = detector.handle_request(self.request("bad", 0, early_confirmation=invalid), models)
            self.assertEqual(raw["reason"], "invalid_request")

    def test_short_tail_realigns_without_voting_or_hiding_a_conflicting_label(self):
        self.audio(seconds=3)
        models = None, "", Mock()
        result = dict(state="detected", language="hi", confidence=.99, margin=.98, voiced_seconds=3)
        with (patch.object(detector, "_probabilities", return_value=[1.] * 94),
              patch.object(detector, "classify", return_value=result)):
            stable = detector.handle_request(self.request("tail", 0, confirmation_tail="hinglish"), models)
            self.assertEqual((stable["state"], stable["next_cursor_seconds"]), ("unresolved", 3))
            contrary = detector.handle_request(self.request("tail", 0, confirmation_tail="ta"), models)
            self.assertEqual((contrary["reason"], contrary["next_cursor_seconds"]), ("conflicting_languages", 0))
            both = detector.handle_request(self.request("bad", 0, early_confirmation="ta",
                                                       confirmation_tail="ta"), models)
            self.assertEqual(both["reason"], "invalid_request")
        sparse = dict(state="unresolved", reason="insufficient_speech", start_seconds=3,
                      end_seconds=5, next_cursor_seconds=3)
        self.assertEqual(detector.confirmation_tail(sparse, 3, "ta")["next_cursor_seconds"], 5)
        full = dict(result, end_seconds=4, next_cursor_seconds=4)
        self.assertEqual(detector.confirmation_tail(full, 0, "ta"), full)

    def test_partial_voice_and_silence_have_distinct_cursor_behavior(self):
        self.audio(seconds=4)
        models = None, "", Mock()
        request = self.request("partial", 0)
        with patch.object(detector, "_probabilities", return_value=[0.] * 100 + [.9] * 25):
            pending = detector.handle_request(request, models)
        self.assertEqual((pending["reason"], pending["next_cursor_seconds"]), ("insufficient_speech", 0))
        with patch.object(detector, "_probabilities", return_value=[0.] * 125):
            silent = detector.handle_request(request, models)
        self.assertEqual(silent["next_cursor_seconds"], 4)
        self.audio(sequence=1, start=4, seconds=10)
        with patch.object(detector, "_probabilities", return_value=[0.] * 350 + [.9] * 25):
            boundary = detector.handle_request(request, models)
        self.assertEqual((boundary["end_seconds"], boundary["next_cursor_seconds"]), (12, 10))
        models[2].assert_not_called()

    def test_service_recovers_from_bad_requests_and_preserves_cursor_after_cancel(self):
        models = None, "", Mock()
        for line in ("{", b"\xff", "[]", self.request("bad", -1), self.request("bad", True),
                     self.request("bad", float("nan")), self.request("bad", 0, session="relative")):
            result = detector.handle_request(line, models)
            self.assertEqual(result["reason"], "invalid_request")
            self.assertEqual(result["next_cursor_seconds"], 0)
        self.audio()
        flag = self.root / "cancel"
        request = self.request("cancel", 1, cancel_file=str(flag))
        flag.touch()
        self.assertEqual(detector.handle_request(request, models)["reason"], "cancelled")
        flag.unlink()

        def reject_late(*args):
            flag.touch()
            return {"state": "detected", "language": "fr", "confidence": .99, "margin": .95, "voiced_seconds": 3}

        with (patch.object(detector, "_probabilities", return_value=[1.] * 94),
              patch.object(detector, "classify", side_effect=reject_late)):
            result = detector.handle_request(request, models)
        self.assertEqual(result, {"state": "unresolved", "reason": "cancelled", "id": "cancel",
                                  "start_seconds": 1, "end_seconds": 1, "next_cursor_seconds": 1})
        self.assertEqual(detector.handle_request(self.request("next", 4), models)["reason"], "insufficient_speech")

    def test_unresolved_followup_checks_disjoint_windows_at_the_pause(self):
        self.audio(seconds=13)
        models = None, "", Mock()
        first = dict(state="detected", language="hi", confidence=.98, margin=.95, voiced_seconds=5)
        other = dict(first, language="en")
        def check(predictions):
            # Sparse speech in the three new seconds, then a fixed VAD
            # endpoint at 10.24 in the full context, with a long pause.
            levels = [[.9] * 8 + [0.] * 86, [.9] * 320 + [0.] * 87, [1.] * 157, [1.] * 157]
            with (patch.object(detector, "_probabilities", side_effect=levels),
                  patch.object(detector, "classify", side_effect=predictions)):
                return detector.handle_request(self.request("probe", 10, early_confirmation="hinglish",
                                                            return_floor=0), models)
        result = check([first, other])
        left, right = result["return_pair"]
        self.assertEqual(result["next_cursor_seconds"], 13)
        self.assertAlmostEqual(left["start_seconds"], .24)
        self.assertEqual(left["end_seconds"], right["start_seconds"])
        self.assertAlmostEqual(right["end_seconds"], 10.24)
        for bad in (dict(other, language="ur"), dict(other, confidence=.94), dict(other, margin=.2),
                    detector.unresolved("low_confidence")):
            rejected = check([first, bad])
            self.assertNotIn("return_pair", rejected)
            self.assertEqual(rejected["next_cursor_seconds"], 10)

    def test_no_return_pair_without_pause_or_with_competing_tracks(self):
        self.audio(seconds=13)
        models = None, "", Mock()
        with (patch.object(detector, "_probabilities", return_value=[.98] * 407),
              patch.object(detector, "classify") as classify):
            self.assertIsNone(detector.return_pair(self.root, 10, 0, 13, models, lambda: None))
            self.audio("microphone", seconds=13)
            with patch.object(detector, "_probabilities", return_value=[.98] * 320 + [0.] * 87):
                self.assertIsNone(detector.return_pair(self.root, 10, 0, 13, models, lambda: None))
            classify.assert_not_called()

    def test_return_context_cannot_override_a_contradiction_or_manual_selection(self):
        models = None, "", Mock()
        with patch.object(detector, "return_pair") as retry:
            for raw in (detector.unresolved("conflicting_languages"), dict(state="detected", language="gu")):
                self.assertIs(detector.check_return(self.root, 10, 0, raw, raw, models, lambda: None), raw)
            for invalid in (True, -1, 10, "0", float("nan")):
                result = detector.handle_request(self.request("invalid", 10, return_floor=invalid), models)
                self.assertEqual(result["reason"], "invalid_request")
            detector.handle_request(self.request("standard", 0), models)
            retry.assert_not_called()

    def test_native_local_paths_and_network_namespaces(self):
        for remote in (r"\\server\share\data", r"\\?\UNC\server\share\data", r"\\.\pipe\device"):
            with self.assertRaisesRegex(detector.ProbeFailure, "invalid_request"):
                detector.local_request_path(remote)
        if self.root.drive:
            canonical = "\\\\?\\" + str(self.root)
            self.assertEqual(detector.local_request_path(canonical), Path(canonical))

    def test_low_confidence_and_conflicting_tracks_consume_only_the_current_window(self):
        self.audio()
        self.audio("microphone")
        models = None, "", Mock()
        positive = {"state": "detected", "confidence": .99, "margin": .98, "voiced_seconds": 4}
        for predictions, reason in (([detector.unresolved("low_confidence")] * 2, "low_confidence"),
                                    ([{**positive, "language": "hi"}, {**positive, "language": "fr"}],
                                     "conflicting_languages")):
            with (patch.object(detector, "_probabilities", return_value=[1.] * 125),
                  patch.object(detector, "classify", side_effect=predictions)):
                result = detector.handle_request(self.request("probe", 0), models)
            self.assertEqual((result["reason"], result["next_cursor_seconds"]), (reason, 4))
