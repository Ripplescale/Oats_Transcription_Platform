"""Preview setup uses a synthetic package, never an installed workspace."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import setup_windows_live as preview


class WindowsLivePreviewTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.preview = self.root / "preview data"
        self.installed = self.root / "installed"
        self.runtime = self.installed / "runtime.json"
        package = self.installed / "packages" / ("a" * 21)
        self.python = package / "sherpa-venv/Scripts/python.exe"
        self.python.parent.mkdir(parents=True)
        self.python.write_bytes(b"never run")
        self.pack = package / "models/nemotron"
        self.pack.mkdir(parents=True)
        hashes = {}
        for role, name in preview.NEMOTRON_FILES.items():
            content = role.encode()
            (self.pack / name).write_bytes(content)
            hashes[role] = hashlib.sha256(content).hexdigest()
        self.model = {"backend": "sherpa_onnx", "python_executable": str(self.python),
                      "languages": {"ja": {"files": preview.NEMOTRON_FILES, "sha256": hashes,
                                           "source_revision": "560ms-int8-2026-06-11",
                                           "artifact_path": str(self.pack), "unrelated": "private-fixture-only"}}}
        pins = patch.object(preview, "NEMOTRON_SHA256", hashes.copy())
        pins.start()
        self.addCleanup(pins.stop)
        self.save()

    def save(self):
        value = {"models": {"nemotron": self.model, "trelis": {"cache_dir": "private-fixture-only"}},
                 "worker_script": "private-fixture-only", "network_inference": True, "unrelated": "private-fixture-only"}
        self.runtime.write_text(json.dumps(value), encoding="utf-8")

    def test_preview_shares_only_pinned_assets_and_starts_with_an_empty_database(self):
        original = self.runtime.read_bytes()
        (self.installed / "meeting_minutes.sqlite").write_bytes(b"private-fixture-only")
        path = preview.prepare(self.runtime, self.preview)
        self.assertEqual(self.runtime.read_bytes(), original)
        self.assertEqual((self.installed / "meeting_minutes.sqlite").read_bytes(), b"private-fixture-only")
        self.assertNotIn("private-fixture-only", path.read_text(encoding="utf-8"))
        config = preview.read_json(path)
        self.assertFalse(config["network_inference"])
        self.assertEqual(set(config["models"]), {"nemotron"})
        self.assertEqual(Path(config["python_executable"]), self.python)
        receipt = config["models"]["nemotron"]["languages"]["ja"]
        self.assertEqual(Path(receipt["artifact_path"]), self.pack)
        for mode in ("english", "hindi", "hinglish"):
            spec, run = preview.worker.job_model(config, {"profile": "nemotron-20", "language_mode": mode,
                                                         "workflow_role": "live-final"})
            if mode == "english" and config.get("preview_english_path"):
                self.assertEqual(spec["id"], "zipformer")
                self.assertTrue(config["preview_windows_speakers"])
                modules = self.preview / "runtime" / "windows-speakers"
                self.assertTrue((modules / "onnxruntime/capi/onnxruntime_pybind11_state.pyd").is_file())
                self.assertTrue((modules / "packaging/__init__.py").is_file())
                self.assertTrue(Path(run["artifact_path"]).is_relative_to(self.preview))
            else:
                self.assertEqual(spec["id"], "nemotron")
                self.assertEqual(Path(run["artifact_path"]), self.pack)
        for key in ("worker_script", "registry_path"):
            local = Path(config[key])
            self.assertTrue(local.is_file() and local.is_relative_to(self.preview))
        database = self.preview / "meeting_minutes.sqlite"
        self.assertTrue(database.is_file())
        with closing(sqlite3.connect(database)) as connection:
            self.assertEqual(connection.execute("SELECT name FROM sqlite_master").fetchall(), [])

    def test_speaker_wheels_are_verified_and_isolated(self):
        (self.preview / "runtime").mkdir(parents=True)
        wheels = self.root / "speaker-wheels"
        wheels.mkdir()
        wheel = wheels / "onnxruntime-test.whl"
        with zipfile.ZipFile(wheel, "w") as out:
            out.writestr("onnxruntime/__init__.py", "# fixture")
            out.writestr("unrelated.pth", "# fixture")
        dest = self.preview / "runtime/windows-speakers"
        with patch.object(preview, "SPEAKER_WHEELS", {wheel.name: "0" * 64}):
            with self.assertRaisesRegex(ValueError, "checksum"):
                preview._speaker_modules(self.root, self.preview)
            self.assertFalse(dest.exists())
        with patch.object(preview, "SPEAKER_WHEELS", {wheel.name: hashlib.sha256(wheel.read_bytes()).hexdigest()}):
            preview._speaker_modules(self.root, self.preview)
        self.assertEqual((dest / "onnxruntime/__init__.py").read_text(), "# fixture")
        self.assertFalse((dest / "unrelated.pth").exists())
        self.assertFalse((self.python.parent.parent / "Lib/site-packages").exists())

    def test_es_only_receipt_uses_the_same_pack(self):
        languages = self.model["languages"]
        languages["es"] = languages.pop("ja")
        self.save()
        config = preview.read_json(preview.prepare(self.runtime, self.preview))
        self.assertEqual(list(config["models"]["nemotron"]["languages"]), ["es"])

    def test_rejects_existing_nested_relative_or_synced_location(self):
        for destination in [self.installed, self.installed / "child", self.root, Path("relative"),
                            self.root / "OneDrive - preview" / "data"]:
            with self.subTest(destination=destination), self.assertRaises(ValueError):
                preview.prepare(self.runtime, destination)

    def test_rejects_tampered_assets_and_receipts_before_staging(self):
        (self.pack / preview.NEMOTRON_FILES["tokens"]).write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "checksum"):
            preview.prepare(self.runtime, self.preview)
        self.model["languages"]["ja"]["sha256"]["tokens"] = hashlib.sha256(b"changed").hexdigest()
        self.save()
        with self.assertRaisesRegex(ValueError, "receipt"):
            preview.prepare(self.runtime, self.preview)
        self.assertFalse(self.preview.exists())

    def test_rejects_interpreter_outside_verified_package(self):
        alternative = self.root / "python.exe"
        alternative.write_bytes(b"never run")
        self.model["python_executable"] = str(alternative)
        self.save()
        with self.assertRaisesRegex(ValueError, "interpreter"):
            preview.prepare(self.runtime, self.preview)
        self.assertFalse(self.preview.exists())


if __name__ == "__main__":
    unittest.main()
