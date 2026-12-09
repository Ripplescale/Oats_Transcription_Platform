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

    def audio(self, track="system", value=1024):
        path = self.root / (track + ".wav")
        with wave.open(str(path), "wb") as out:
            out.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            out.writeframes(np.full(64000, value, dtype="<i2").tobytes())
        row = {"kind": "audio_chunk", "track": track, "sequence": 0, "sample_rate": 16000,
               "sample_count": 64000, "start_seconds": 0, "end_seconds": 4, "file": path.name,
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
