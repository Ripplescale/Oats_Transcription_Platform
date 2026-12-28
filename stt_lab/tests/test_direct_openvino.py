"""Exercise the opted-in runtime API with small authenticated assets and fake GPU requests."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import wave

import numpy as np

from sttbench.runtime import api, direct_openvino as direct, direct_openvino_assets as assets


def write_assets(folder, files):
    pins = {}
    for name, value in files.items():
        payload = json.dumps(value).encode("utf-8")
        (folder / name).write_bytes(payload)
        pins[name] = (len(payload), hashlib.sha256(payload).hexdigest())
    return pins


class DirectOpenVINOContracts(unittest.TestCase):
    def setUp(self):
        api.reset_runtime_cache()
        self.addCleanup(api.reset_runtime_cache)
        temporary = tempfile.TemporaryDirectory(prefix="direct-trelis-test-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.source, self.export, self.cache = (root / name for name in ("source", "export", "cache"))
        for folder in (self.source, self.export, self.cache):
            folder.mkdir()
        model_id, repo_id, revision = assets.TRELIS_IDENTITY
        self.spec = {"model_id": model_id, "repo_id": repo_id, "source_revision": revision,
                     "artifact_path": str(self.source), "decoding": {"language": "hi", "mixed_code": True}}
        self.config = {"backend": "openvino", "meeting_direct_openvino": True, "device": "GPU",
                       "export_path": str(self.export), "cache_dir": str(self.cache)}
        self.processor = {"n_fft": 400, "hop_length": 160, "n_samples": 480000}
        self.source_pins = write_assets(self.source, {"artifact-manifest.json": {},
                                                      "preprocessor_config.json": self.processor})
        self.export_pins = write_assets(self.export, {"export-complete.json": {}})
        self.export_pins.update(write_assets(self.export, {"conversion-provenance.json": {
            "model_id": model_id, "source_repo_id": repo_id, "source_revision": revision,
            "source_manifest_sha256": self.source_pins["artifact-manifest.json"][1],
            "export_manifest_sha256": self.export_pins["export-complete.json"][1],
        }}))
        self.enterContext(patch.object(assets, "SOURCE_FILES", self.source_pins))
        self.enterContext(patch.object(assets, "EXPORT_FILES", self.export_pins))
        self.wav = root / "clip.wav"
        with wave.open(str(self.wav), "wb") as output:
            output.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            output.writeframes(b"\x01\0" * 1600)

        prompts = {"<|startoftranscript|>": 50258, "<|en|>": 50259, "<|hi|>": 50276,
                   "<|transcribe|>": 50360, "<|notimestamps|>": 50364}
        tokenizer = SimpleNamespace(token_to_id=prompts.__getitem__,
                                    encode=Mock(return_value=SimpleNamespace(ids=[51866])),
                                    decode=Mock(return_value="matching words"))
        self.encoder = Mock()
        self.encoder.get_tensor.return_value.data = np.zeros((1, 1, 1280), dtype=np.float32)
        self.decoder = Mock()
        def score(name):
            scores = np.zeros((1, 1, 51867), dtype=np.float32)
            scores[0, 0, 1] = 10     # Suppressed for the entire window.
            scores[0, 0, 50257] = 9  # Suppressed only at the start.
            scores[0, 0, 9] = 8
            return SimpleNamespace(data=scores)
        self.decoder.get_tensor.side_effect = score
        graphs = {name: SimpleNamespace(get_property=lambda _: ["GPU.0"],
                                        create_infer_request=Mock(return_value=request))
                  for name, request in (("encoder", self.encoder), ("decoder", self.decoder))}
        self.model = direct.CompiledTrelis(
            np=np, tokenizer=tokenizer, models=graphs, processor=self.processor,
            input_dtypes={"encoder": {"input_features": np.float32}, "decoder": {
                "input_ids": np.int64, "encoder_hidden_states": np.float32, "beam_idx": np.int32,
            }},
            generation={"decoder_start_token_id": 50258, "lang_to_id": {"<|en|>": 50259, "<|hi|>": 50276},
                        "task_to_id": {"transcribe": 50360}, "no_timestamps_token_id": 50364,
                        "eos_token_id": 50257, "suppress_tokens": [1], "begin_suppress_tokens": [50257]},
            max_target_positions=448, hann=np.hanning(401)[:-1].astype(np.float32),
            mel_filters=direct._slaney_filters(np, 16000, 400, 128), packages={},
            disk_cache_hits={"encoder": True, "decoder": False},
        )
        self.load = self.enterContext(patch.object(direct, "load", return_value=self.model))

    def test_blocked_fft_preserves_full_window_features_bit_for_bit(self):
        rng = np.random.default_rng(712)
        for count in (1, 5 * 16000 + 3, 10 * 16000, 30 * 16000):
            with self.subTest(count=count):
                samples = rng.integers(-32768, 32768, size=count, dtype="<i2")
                padded = np.pad(samples.astype(np.float32) / np.float32(32768), (0, 480000-count))
                centered = np.pad(padded, (200, 200), mode="reflect")
                frames = np.lib.stride_tricks.sliding_window_view(centered, 400)[::160][:-1]
                spectrum = np.fft.rfft(frames * self.model.hann, axis=1).astype(np.complex64)
                mel = self.model.mel_filters.T @ np.square(np.abs(spectrum)).T
                log_mel = np.log10(np.maximum(mel, np.float32(1e-10)))
                expected = (np.maximum(log_mel, log_mel.max() - np.float32(8)) + np.float32(4)) / np.float32(4)
                actual = direct._features(self.model, samples.tobytes())
                self.assertTrue(actual.flags.c_contiguous)
                np.testing.assert_array_equal(actual, expected[None, :, :], strict=True)

    def test_warmup_and_hinglish_window_use_direct_graph_and_stock_diagnostics(self):
        ready = api.warmup(self.spec, self.config)
        self.assertEqual(ready["status"], "ok", ready)
        self.assertEqual(ready["provenance"]["implementation"], "direct_openvino")
        self.assertEqual(ready["provenance"]["openvino_disk_cache_hits"], {"encoder": True, "decoder": False})
        self.encoder.infer.assert_not_called()
        result = api.transcribe(self.spec, self.wav, self.config)
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(result["text"], "matching words")
        self.assertTrue(result["provenance"]["model_reused"])
        self.assertEqual(result["provenance"]["decoder_prefix_ids"], [50258, 50276, 51866, 50360, 50364])
        inputs = [call.args[0]["input_ids"].tolist() for call in self.decoder.infer.call_args_list]
        self.assertEqual(inputs, [[[50258, 50276, 51866, 50360, 50364]], [[9]]])
        self.decoder.reset_state.assert_called_once()
        self.assertTrue(self.encoder.infer.call_args.kwargs["share_outputs"])
        self.assertTrue(all(call.kwargs["share_outputs"] for call in self.decoder.infer.call_args_list))
        self.model.tokenizer.decode.assert_called_once_with([9, 50257], skip_special_tokens=True)
        self.assertEqual(result["decoding_diagnostics"]["generated_token_count"], 2)
        self.assertTrue(result["decoding_diagnostics"]["ended_with_eos"])
        self.assertFalse(result["decoding_diagnostics"]["token_cap_reached"])
        self.load.assert_called_once()

    def test_opening_words_observe_only_complete_words_and_preserve_generated_ids(self):
        # No second model call, no early commitment of a UTF-8 fragment.
        self.model.tokenizer.decode.side_effect = ["incomplete\ufffd word", "नमस्ते दुनिया"]
        seen = []
        result = api.transcribe(self.spec, self.wav, {**self.config, "_opening_words": seen.append})
        self.assertEqual(seen, [])
        self.assertEqual(result["text"], "नमस्ते दुनिया")
        self.model.tokenizer.decode.side_effect = ["नमस्ते दु", "नमस्ते दुनिया"]
        previewed = api.transcribe(self.spec, self.wav, {**self.config, "_opening_words": seen.append})
        self.assertEqual(seen, [["नमस्ते"]])
        self.assertEqual(previewed["text"], result["text"])
        self.assertEqual(previewed["decoding_diagnostics"], result["decoding_diagnostics"])
        self.assertEqual(self.decoder.infer.call_count, 4)

    def test_failed_opening_display_cannot_interrupt_recognition_or_change_backends(self):
        display = Mock(side_effect=OSError("status file busy"))
        result = api.transcribe(self.spec, self.wav, {**self.config, "_opening_words": display})
        display.assert_called_once_with(["matching"])
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(result["text"], "matching words")
        self.assertEqual(result["provenance"]["implementation"], "direct_openvino")
        self.assertEqual(self.decoder.infer.call_count, 2)

    def test_english_prefix_with_token_cap(self):
        spec = {**self.spec, "decoding": {"language": "en", "mixed_code": False}}
        result = api.transcribe(spec, self.wav, {**self.config, "max_new_tokens": 1})
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(self.decoder.infer.call_args.args[0]["input_ids"].tolist(), [[50258, 50259, 50360, 50364]])
        self.assertTrue(result["decoding_diagnostics"]["token_cap_reached"])
        self.assertFalse(result["decoding_diagnostics"]["ended_with_eos"])

    def test_tampered_processor_stops_before_inference_even_after_warmup(self):
        self.assertEqual(api.warmup(self.spec, self.config)["status"], "ok")
        path = self.source / "preprocessor_config.json"
        metadata = path.stat()
        contents = path.read_bytes()
        path.write_bytes(b"#" + contents[1:])
        os.utime(path, ns=(metadata.st_atime_ns, metadata.st_mtime_ns + 1_000_000_000))
        with patch.object(api, "verify_model_assets") as stock:
            result = api.transcribe(self.spec, self.wav, self.config)
        self.assertEqual(result["error"]["code"], "direct_assets_unverified", result)
        stock.assert_not_called()
        self.encoder.infer.assert_not_called()

    def test_cancellation_after_decoder_step_never_falls_back(self):
        with patch.object(api, "verify_model_assets") as stock:
            result = api.transcribe(self.spec, self.wav, self.config,
                                    should_continue=lambda: self.decoder.infer.call_count == 0)
        self.assertEqual(result["status"], "cancelled", result)
        self.assertEqual(result["error"]["code"], "cancelled")
        self.assertEqual((result["text"], result["segments"]), ("", []))
        self.decoder.infer.assert_called_once()
        stock.assert_not_called()

    def test_technical_failure_reuses_verified_stock_route_without_direct_retry(self):
        self.load.side_effect = RuntimeError("GPU plugin rejected direct graph")
        source = {"ok": True, "artifact_path": str(self.source),
                  "manifest_sha256": self.source_pins["artifact-manifest.json"][1]}
        export = {"ok": True, "sidecar_sha256": self.export_pins["conversion-provenance.json"][1],
                  "export_manifest_sha256": self.export_pins["export-complete.json"][1]}
        with patch.object(api, "verify_model_assets", return_value=source) as verify_source, \
                patch.object(api, "verify_openvino_assets", return_value=export) as verify_export, \
                patch.object(api, "_openvino_whisper") as stock:
            for _ in range(2):
                result = api.warmup(self.spec, self.config)
                self.assertEqual(result["status"], "ok", result)
                self.assertEqual(result["provenance"]["implementation"], "optimum_openvino")
                self.assertEqual(result["provenance"]["direct_openvino_fallback"]["code"], "RuntimeError")
        self.load.assert_called_once()
        self.assertEqual((verify_source.call_count, verify_export.call_count, stock.call_count), (2, 2, 2))

    def test_technical_failure_cannot_fall_back_to_different_conversion(self):
        self.load.side_effect = RuntimeError("GPU plugin rejected direct graph")
        source = {"ok": True, "artifact_path": str(self.source),
                  "manifest_sha256": self.source_pins["artifact-manifest.json"][1]}
        with patch.object(api, "verify_model_assets", return_value=source), \
                patch.object(api, "verify_openvino_assets", return_value={"ok": True}), \
                patch.object(api, "_openvino_whisper") as stock:
            result = api.warmup(self.spec, self.config)
        self.assertEqual(result["error"]["code"], "direct_assets_unverified", result)
        stock.assert_not_called()

    def test_custom_conversion_on_the_same_source_revision_keeps_stock_route(self):
        sidecar = self.export / "conversion-provenance.json"
        sidecar.write_bytes(sidecar.read_bytes() + b"\n")
        source = {"ok": True, "artifact_path": str(self.source), "manifest_sha256": "custom source"}
        export = {"ok": True, "sidecar_sha256": "custom conversion"}
        with patch.object(api, "verify_model_assets", return_value=source), \
                patch.object(api, "verify_openvino_assets", return_value=export), \
                patch.object(api, "_openvino_whisper") as stock:
            result = api.warmup(self.spec, self.config)
        self.assertEqual(result["status"], "ok", result)
        self.assertNotIn("direct_openvino_fallback", result["provenance"])
        stock.assert_called_once()
        self.load.assert_not_called()

    def test_changed_receipt_in_an_official_setup_stops_before_stock_or_direct_load(self):
        for setup_id in assets.SETUP_IDS:
            with self.subTest(setup_id=setup_id):
                trelis = self.source.parent / "packages" / setup_id / "models" / "trelis"
                shutil.copytree(self.source, trelis / "source")
                shutil.copytree(self.export, trelis / "openvino")
                sidecar = trelis / "openvino" / "conversion-provenance.json"
                sidecar.write_bytes(sidecar.read_bytes() + b"\n")
                with patch.object(api, "verify_model_assets") as stock:
                    result = api.warmup({**self.spec, "artifact_path": str(trelis / "source")},
                                        {**self.config, "export_path": str(trelis / "openvino")})
                self.assertEqual(result["error"]["code"], "direct_assets_unverified", result)
                stock.assert_not_called()
                self.load.assert_not_called()
