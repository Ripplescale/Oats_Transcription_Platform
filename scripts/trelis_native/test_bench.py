"""Run with unittest discover. No model, audio devices or network are used."""
from copy import deepcopy
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bench
from bench import get_prompt
from compare import analyze
from trelis_mlx_probe import _prefix


def report():
    row = dict(rss_mib=2100, peak_mib=2400, audio_s=10, language="english",
               sample="cv_india/0", words=8, errors=1, seconds=3.0,
               text_hash="raw", normalized_hash="nfc", pcm="first")
    return dict(loaded={"rss_mib": 1900, "peak_mib": 2200}, warmup=dict(row), samples=[
        row, dict(row, sample="cv_india/1", pcm="second")],
        mode="ct2", host="Windows", arch="AMD64", revision="same", load_s=4)


class TrelisTests(unittest.TestCase):
    def test_prompt_ids_match_on_all_three_language_settings(self):
        special = {"<|startoftranscript|>": 50258, "<|en|>": 50259, "<|hi|>": 50276,
                   "<|mixedcode|>": 51866, "<|transcribe|>": 50360, "<|notimestamps|>": 50364}
        generation = {"decoder_start_token_id": 50258, "lang_to_id": special,
                      "task_to_id": {"transcribe": 50360}, "no_timestamps_token_id": 50364}
        for language, middle in (("english", [50259]), ("hindi", [50276]), ("hinglish", [50276, 51866])):
            target = [50258, *middle, 50360, 50364]
            self.assertEqual(get_prompt(special, language), target)
            self.assertEqual(_prefix(special, generation, language), target)
        special["<|mixedcode|>"] = 8
        with self.assertRaises(ValueError):
            get_prompt(special, "hinglish")
        with self.assertRaises(ValueError):
            _prefix(special, generation, "hinglish")

    def test_never_match_mismatched_audio_prompt_or_revision(self):
        ref = report()
        for key in ("language", "pcm", "words", "sample", "audio_s", "revision"):
            copy = deepcopy(ref)
            change = copy if key == "revision" else copy["samples"][0]
            change[key] = "different"
            with self.assertRaises(ValueError):
                analyze(copy, ref, ref)

    def test_aggregate_does_not_hide_errors_or_backlog(self):
        ref, sample = report(), report()
        sample["samples"][0].update(errors=0, seconds=4)
        sample["samples"][1].update(errors=2, seconds=7, normalized_hash="altered", text_hash="altered")
        r = analyze(sample, ref, ref)
        self.assertEqual(r["groups"]["cv_india"]["edits"], 2)
        self.assertEqual(r["more_word_errors"], ["cv_india/1"])
        self.assertEqual(r["changed_outputs"], ["cv_india/1"])
        self.assertFalse(r["no_slower_than_windows_cpu"])
        self.assertIsNone(r["all_measured_pairs_fit_10s"])

    def test_paired_peak_and_timing_are_observed_not_extrapolated(self):
        ref, sample = report(), report()
        sample["pairs"] = [dict(indices=[0, 1], seconds=11, edits=[2, 1],
                                text_hashes=["changed", "raw"], rss_mib=2330, peak_mib=2990)]
        r = analyze(sample, ref, ref)
        pair, = r["pairs"]
        self.assertEqual(pair["serial_estimate_s"], 6)
        self.assertFalse(r["all_measured_pairs_fit_10s"])
        self.assertFalse(pair["same_as_separate"])
        self.assertFalse(pair["same_as_reference"])
        self.assertFalse(r["peak_worker_under_3gb"])
        sample["pairs"][0]["indices"] = [1, 1]
        with self.assertRaises(ValueError):
            analyze(sample, ref, ref)

    def test_windows_gpu_report_uses_identical_clips_and_sequential_pairs(self):
        clips = [dict(reference="word", language="english", seconds=10, name=f"clip/{i}",
                      pcm_sha256=str(i)) for i in range(10)]
        calls = []
        def infer(raw, language):
            calls.append(raw)
            return "word"
        infer.batch = lambda windows, language: [infer(raw, language) for raw in windows]
        with patch.object(bench, "read", return_value=clips), patch.object(
                bench, "pcm", side_effect=lambda path, digest: digest), patch.object(
                bench, "memory", return_value={"rss_mib": 100, "peak_mib": 150}), patch(
                "sttbench.local_worker.disable_network"), redirect_stdout(StringIO()):
            measured = bench.bench(Path.cwd(), "worker_openvino", windows_factory=lambda: infer)
        self.assertEqual(len(calls), 17)
        self.assertEqual(calls[-6:], ["0", "1", "2", "4", "7", "8"])
        self.assertEqual([row["errors"] for row in measured["samples"]], [0] * 10)
        self.assertTrue(all(r["strategy"] == "sequential_oats" for r in measured["pairs"]))

    def test_apple_memory_check_requires_physical_footprint(self):
        sample = report()
        sample.update(host="Darwin", arch="arm64")
        with self.assertRaises(ValueError):
            analyze(sample, report(), report())

    def test_separate_loading_from_decoding_and_count_unified_memory_once(self):
        ref = report()
        ref["loaded"].update(physical_peak_mib=3010)
        ref["samples"][0].update(physical_mib=2610, allocator={"reserved_mib": 2150, "peak_mib": 2480})
        r = analyze(ref, ref, ref)
        self.assertEqual(r["active_high_mib"], 2610)
        self.assertTrue(r["active_worker_under_3gb"])
        self.assertFalse(r["peak_worker_under_3gb"])
        ref["samples"][0].update(physical_mib=2870)  # Above three billion bytes, below 3 GiB.
        self.assertFalse(analyze(ref, ref, ref)["active_worker_under_3gb"])


if __name__ == "__main__":
    unittest.main()
