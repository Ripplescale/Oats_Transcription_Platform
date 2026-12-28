"""Offline installation checks using synthetic package bytes and no audio devices."""
import hashlib
import io
from pathlib import Path
import sys
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import wave

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import setup_macos as setup
from sttbench.manifest import read_json
from sttbench.runtime import api


class MacSetupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="Oats setup test ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def test_english_dependencies_are_separate_and_pinned(self):
        requirements = setup.call_requirements()
        self.assertNotIn("torch==", requirements)
        self.assertNotIn("transformers==", requirements)
        for line in requirements.splitlines():
            self.assertIn(line, setup.LOCK.read_text().splitlines())
            self.assertIn("--hash=sha256:", line)
        for name in ("numpy", "scipy", "sherpa-onnx", "sherpa-onnx-core", "onnxruntime"):
            self.assertIn(name + "==", requirements)

    def test_english_setup_needs_no_large_models_and_can_upgrade(self):
        # Other tests temporarily change sys.modules. Patch the exact module
        # resolved by the installer's local import, even after those tests run.
        from importlib import import_module
        live_english = import_module("sttbench.live_english")
        active = self.root / "runtime.json"
        def pack(lab, data, config):
            config["preview_english_path"] = str(data / "english")

        with (patch.object(live_english, "install_if_bundled", side_effect=pack),
              patch.object(setup.worker, "install_speech_gate", return_value={}),
              patch.object(setup, "verify_english") as verify,
              patch.object(setup, "disable_network"),
              patch.object(setup.model_assets, "fetch", return_value={"artifact_path": "test"}) as large,
              patch.object(setup, "install_nemotron", return_value={}) as shared,
              patch.object(setup, "smoke_test")):
            verify.side_effect = ValueError("test decode failed")
            with self.assertRaisesRegex(ValueError, "test decode failed"):
                setup.provision_english(self.root)
            self.assertFalse(active.exists())
            verify.side_effect = None
            setup.provision_english(self.root)
            quick = read_json(active)
            self.assertEqual(set(quick["models"]), {"nemotron"})
            self.assertEqual(quick["models"]["nemotron"]["languages"], {})
            request = {"profile": "nemotron-20", "language_mode": "english", "workflow_role": "live-final"}
            self.assertEqual(setup.job_model(quick, request)[0]["id"], "zipformer")
            large.assert_not_called()
            shared.assert_not_called()
            setup.provision(self.root, False, False)
            full = read_json(active)
            self.assertIn("trelis", full["models"])
            self.assertEqual(full["preview_english_path"], quick["preview_english_path"])
            self.assertEqual(read_json(next((self.root / "runtime").glob("previous-*.json"))), quick)
            with self.assertRaisesRegex(ValueError, "existing speech installation"):
                setup.provision_english(self.root)
            self.assertEqual(read_json(active), full)

    def test_native_cpu_is_selected_even_if_metal_is_available(self):
        cpu = setup.trelis_config("/tmp/trelis")
        torch = SimpleNamespace(float32="float", set_num_threads=lambda n: None,
                                backends=SimpleNamespace(mps=SimpleNamespace(is_available=lambda: True)))
        self.assertEqual(api._device_dtype(torch, cpu), ("cpu", "float", "float32"))
        self.assertFalse(cpu["meeting_direct_openvino"])

    def test_setup_smokes_the_real_routes_before_atomic_activation(self):
        model = self.root / "model"
        model.mkdir()
        files = setup.multilingual.NEMOTRON_FILES
        for role, filename in files.items():
            (model / filename).write_bytes(role.encode())
        receipt = {"artifact_path": str(model), "files": files, "source_revision": "560ms-int8-2026-06-11",
                   "sha256": {key: hashlib.sha256(key.encode()).hexdigest() for key in files}}
        with patch.object(setup.model_assets, "fetch", return_value={"artifact_path": str(model)}), \
             patch.object(setup.worker, "install_speech_gate", return_value={}), \
             patch.object(setup, "install_nemotron", return_value={"ja": receipt}), \
             patch.object(setup, "disable_network"), \
             patch.object(setup, "transcribe", return_value={"status": "ok"}) as run:
            setup.provision(self.root, False, True)
            config = read_json(self.root / "runtime.json")
            self.assertTrue(Path(config["worker_script"]).is_file())
            self.assertTrue(Path(config["registry_path"]).is_file())
            self.assertEqual(config["models"]["trelis"]["device"], "gpu")
            self.assertEqual(config["models"]["trelis"]["backend"], "mlx")
            self.assertTrue(config["models"]["trelis"]["mlx_pair"])
            self.assertEqual(config["models"]["trelis"]["mlx_schedule"], "pipeline")
            self.assertTrue((Path(config["worker_script"]).parent / "sttbench/live_auto.py").is_file())
            self.assertTrue(config["models"]["trelis"]["mac_live_ready"])
            self.assertFalse(config["network_inference"])
            self.assertEqual([call.args[0]["id"] for call in run.call_args_list], ["trelis", "nemotron"])
            self.assertIn("ja", config["models"]["nemotron"]["languages"])
            spec, _, options = run.call_args_list[0].args
            self.assertTrue(spec["decoding"]["mixed_code"])
            self.assertEqual(options["max_new_tokens"], 2)
            self.assertNotIn("max_new_tokens", config["models"]["trelis"])
            self.assertFalse(options["reuse_model"])

            run.return_value = {"status": "failed", "error": "synthetic model failure"}
            with self.assertRaisesRegex(RuntimeError, "synthetic model failure"):
                setup.provision(self.root, False, False)
            self.assertEqual(config, read_json(self.root / "runtime.json"))

            run.return_value = {"status": "ok"}
            setup.provision(self.root, False, False)
            self.assertFalse(read_json(self.root / "runtime.json")["models"]["trelis"]["mac_live_ready"])
            self.assertEqual(read_json(next((self.root / "runtime").glob("previous-*.json"))), config)

    def test_clean_mac_installs_indic_languages_without_a_benchmark_folder(self):
        models = setup.multilingual
        tree = {f"{code}/model.int8.onnx": {} for code in models.INDIC_LANGUAGES}
        tree["tokens.txt"] = {}
        with patch.object(models, "hf_tree", return_value=tree), \
             patch.object(models, "stage_file", return_value="verified") as stage:
            result = models.stage_indic(None, self.root)
        self.assertIn("ta", result)
        self.assertEqual(stage.call_count, 1 + len(models.INDIC_LANGUAGES))
        self.assertTrue(all(call.kwargs["seed"] is None for call in stage.call_args_list))

    def test_multilingual_smoke_checks_each_installed_family(self):
        config = {"registry_path": str(setup.TOOLS.parent / "models.json"),
                  "models": {"trelis": setup.trelis_config("trelis"),
                             "nemotron": {"backend": "sherpa_onnx", "languages": {"ja": {"files": {}}}},
                             "indicconformer": {"backend": "sherpa_onnx", "languages": {"ta": {"files": {}}}}}}
        checked = []

        def transcribe(spec, wav, runtime):
            with wave.open(str(wav), "rb") as audio:
                self.assertEqual((audio.getframerate(), audio.getnframes()), (16000, 16000))
            checked.append((spec["id"], spec["decoding"]["language"]))
            return {"status": "ok"}

        with patch.object(setup, "transcribe", side_effect=transcribe):
            setup.smoke_test(config, self.root)
        self.assertEqual(checked, [("trelis", "hi"), ("nemotron", "ja"), ("indicconformer", "ta")])

    def test_nemotron_uses_only_verified_regular_files_and_reuses_assets(self):
        files = setup.multilingual.NEMOTRON_FILES
        hashes = {key: hashlib.sha256(key.encode()).hexdigest() for key in files}

        def download(opener, url, path, entry):
            self.assertEqual(entry, setup.NEMOTRON_ARCHIVE)
            with tarfile.open(path, "w:bz2") as archive:
                for key, name in [*files.items(), ("noise", "../../extra")]:
                    item = tarfile.TarInfo(f"{setup.NEMOTRON}/{name}")
                    item.size = len(key)
                    archive.addfile(item, io.BytesIO(key.encode()))

        with patch.object(setup.model_assets, "download_file", side_effect=download) as get, \
             patch.object(setup, "NEMOTRON_SHA256", hashes):
            assets = self.root / "assets"
            receipts = setup.install_nemotron(assets)
            self.assertEqual(len(receipts), 26)
            self.assertEqual(receipts, setup.install_nemotron(assets))
            self.assertFalse((self.root / "extra").exists())
            get.assert_called_once()
            (assets / setup.NEMOTRON / files["tokens"]).write_bytes(b"corrupt")
            with self.assertRaisesRegex(ValueError, "checksum"):
                setup.install_nemotron(assets)

    def test_dependencies_are_hash_pinned_for_each_native_architecture(self):
        pins = [line for line in setup.LOCK.read_text().splitlines() if line and not line.startswith("#")]
        for line in pins:
            self.assertRegex(line, r"^[\w.-]+==[\d.]+.* --hash=sha256:[0-9a-f]{64}$")
        self.assertEqual(sum(line.startswith("torch==") for line in pins), 2)
        for arch in ("arm64", "x86_64"):
            self.assertTrue(any(line.startswith("torch==") and arch in line for line in pins))


if __name__ == "__main__":
    unittest.main()
