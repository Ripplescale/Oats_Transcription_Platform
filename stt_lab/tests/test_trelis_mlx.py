"""Trelis Metal worker contract using a fake engine. No Mac or model required."""
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from sttbench.runtime import api


class TestMetalWorker(unittest.TestCase):
    def setUp(self):
        api.reset_runtime_cache()
        self.addCleanup(api.reset_runtime_cache)
        registry = json.loads((Path(__file__).resolve().parents[1] / "models.json").read_bytes())
        self.spec = next(m for m in registry["models"] if m["id"] == "trelis")
        self.config = dict(backend="mlx", device="gpu", mlx_schedule="compact")
        checked = {name + ".json": "x" for name in (
            "config", "generation_config", "preprocessor_config", "vocab",
            "added_tokens", "model.safetensors.index")}
        self.proof = dict(ok=True, verified_hashes=checked, integrity="manifest_files_verified",
                          artifact_path=str(Path.cwd()), manifest_sha256="original")
        for target, value in [("verify_model_assets", self.proof), ("_read_pcm", (b"pcm", 10.0))]:
            stub = patch.object(api, target, return_value=value)
            stub.start()
            self.addCleanup(stub.stop)
        engine = patch("sttbench.runtime.trelis_mlx.Engine")
        self.engine = engine.start()
        self.addCleanup(engine.stop)
        self.engine.return_value.generate.return_value = ([17, 50257], "spoken words")

    def test_one_resident_engine_across_language_changes(self):
        self.assertEqual(api.warmup(self.spec, self.config)["status"], "ok")
        self.engine.return_value.generate.assert_not_called()
        for name, lang, mixed in [("english", "en", False), ("hindi", "hi", False), ("hinglish", "hi", True)]:
            spec = dict(self.spec, decoding={"language": lang, "mixed_code": mixed})
            result = api.transcribe(spec, Path("audio.wav"), self.config)
            self.assertEqual(result["status"], "ok", result)
            self.assertEqual(self.engine.return_value.generate.call_args.args[1:3], (name, 440))
            self.assertTrue(result["provenance"]["model_reused"])
            self.assertFalse(result["provenance"]["live_latency_verified"])
            self.assertEqual(result["text"], "spoken words")
            self.assertTrue(result["decoding_diagnostics"]["ended_with_eos"])
        self.assertEqual(self.engine.call_count, 1)
        self.proof["manifest_sha256"] = "changed"
        self.assertEqual(api.warmup(self.spec, self.config)["status"], "ok")
        self.assertEqual(self.engine.call_count, 2)
        self.assertEqual(len(api._CACHE), 1)

    def test_reject_unverified_files_and_wrong_model_without_fallback(self):
        for spec, cfg in [(dict(self.spec, source_revision="different"), self.config),
                          (self.spec, dict(self.config, device="cpu")),
                          (self.spec, dict(self.config, num_beams=2)),
                          (self.spec, dict(self.config, mlx_schedule="unknown"))]:
            self.assertNotEqual(api.warmup(spec, cfg)["status"], "ok")
        del self.proof["verified_hashes"]["added_tokens.json"]
        self.assertNotEqual(api.warmup(self.spec, self.config)["status"], "ok")
        self.engine.assert_not_called()

    def test_cap_and_cancel_do_not_publish_false_completion(self):
        self.engine.return_value.generate.return_value = ([17], "short")
        result = api.transcribe(self.spec, "in.wav", dict(self.config, max_new_tokens=1))
        self.assertTrue(result["decoding_diagnostics"]["token_cap_reached"])
        running = [True]
        def cancel(raw, language, maximum, checkpoint):
            running[0] = False
            checkpoint()
        self.engine.return_value.generate.side_effect = cancel
        result = api.transcribe(self.spec, "in.wav", self.config, should_continue=lambda: running[0])
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(result["text"], "")


if __name__ == "__main__":
    unittest.main()
