"""Offline controls for the paired Windows speech trial."""
import hashlib
import io
from pathlib import Path
import unittest
from unittest.mock import patch
import wave

from tools import profile_live_openvino as bench


def generated_wave(frames=160, channels=1):
    output = io.BytesIO()
    with wave.open(output, "wb") as stream:
        stream.setparams((channels, 2, 16000, 0, "NONE", ""))
        stream.writeframes(b"\x01\x00" * frames * channels)
    return output.getvalue()


def load_bytes(payload, digest=None):
    with patch.object(Path, "open", return_value=io.BytesIO(payload)):
        return bench._clip(None, "test.wav", digest or hashlib.sha256(payload).hexdigest())


class LiveOpenvinoTests(unittest.TestCase):
    def test_audio_uses_verified_bytes_and_pads_only_at_end(self):
        payload = generated_wave()
        pcm = load_bytes(payload, hashlib.sha256(payload).hexdigest().upper())
        self.assertEqual(pcm, b"\x01\x00" * 160 + bytes(320000 - 320))
        with self.assertRaisesRegex(ValueError, "SHA256"):
            load_bytes(payload, "a" * 64)

    def test_reject_stereo_overlength_and_truncated_waves(self):
        for payload in (generated_wave(channels=2), generated_wave(160001), generated_wave()[:-1]):
            with self.subTest(size=len(payload)), self.assertRaises(ValueError):
                load_bytes(payload)

    def test_memory_limits_check_both_start_and_running_child(self):
        for full in (True, False):
            start, floor, peak = bench._limits(full)
            self.assertIsNone(bench._stop(full, False, start, peak, False, False))
            self.assertEqual(bench._stop(full, False, start - 1, 0, False, False), "low_available_ram")
            self.assertEqual(bench._stop(full, True, floor - 1, peak, False, False), "low_available_ram")
            self.assertEqual(bench._stop(full, True, start, peak + 1, False, False), "child_memory_limit")
            self.assertEqual(bench._stop(full, True, start, peak, True, False), "worker_active")
            self.assertEqual(bench._stop(full, True, start, peak, False, True), "timeout")

    def test_do_not_start_full_trial_on_busy_laptop(self):
        with patch.object(bench.subprocess, "Popen") as spawn, patch.object(bench, "_available", return_value=4*bench.GIB):
            result = bench._run({"full": True}, float("inf"), lambda: False)
            self.assertEqual(result["stopped"], "low_available_ram")
            spawn.assert_not_called()

    def test_parity_requires_same_pcm_all_outputs_and_no_truncation(self):
        def sample():
            return dict(audio_sha256="clip", windows=[
                dict(output_sha256="tokens", seconds=n, sampled_peak_mib=n*10) for n in (10, 1, 3, 2)])

        baseline = sample()
        trial = sample()
        bench._summarize(trial, baseline)
        self.assertTrue(trial["same_as_baseline"])
        self.assertEqual(trial["median_warm_seconds"], 2)
        self.assertEqual(trial["warm_peak_mib"], 30)
        for case in ("wrong_pcm", "different_result", "truncated"):
            changed = sample()
            if case == "wrong_pcm":
                changed["audio_sha256"] = "other clip"
            if case == "different_result":
                changed["windows"][1]["output_sha256"] = "other tokens"
            if case == "truncated":
                changed["windows"][-1]["token_cap_hit"] = True
            bench._summarize(changed, baseline)
            self.assertFalse(changed["same_as_baseline"])


if __name__ == "__main__":
    unittest.main()
