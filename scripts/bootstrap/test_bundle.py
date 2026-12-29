"""Fixture checks for transport, provenance, relocation and no-clobber setup."""
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import build_bundle as builder
import configure


class BundleTests(unittest.TestCase):
    def test_published_windows_payload_matches_every_model_except_live_settings(self):
        payload = builder.read(Path(__file__).with_name("windows-payload.json"))
        builder.check_reusable_payload(payload)
        if payload["speech_registry_sha256"] == builder.registry_sha256():
            return
        registry = builder.read(builder.REPO / "stt_lab/models.json")
        model = next(m for m in registry["models"] if m["id"] == "nemotron")
        self.assertEqual(model.pop("live_language_prompts"),
                         {"english": "en-US", "hindi": "hi-IN", "hinglish": "auto"})
        self.assertEqual(registry["application_profiles"]["nemotron"], [1, 20])
        registry["application_profiles"]["nemotron"] = [20]
        self.assertEqual(hashlib.sha256(builder.encoded(registry)).hexdigest(),
                         payload["speech_registry_sha256"])
        for field in ("payload_id", "payload_manifest_sha256", "speech_registry_sha256", "sherpa_python"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                builder.check_reusable_payload({**payload, field: "changed"})
        with patch.object(builder, "registry_sha256", return_value="0" * 64), self.assertRaises(ValueError):
            builder.check_reusable_payload(payload)

    def signed_app_fixture(self, directory, version=None):
        node = os.environ.get("OATS_BOOTSTRAP_TEST_NODE") or shutil.which("node")
        if not node:
            self.skipTest("Maintainer Node is required for real signature integration tests")
        version = version or builder.source_app_version()
        directory.mkdir()
        subprocess.run([node, str(Path(__file__).with_name("make_signed_fixture.cjs")), str(directory), version], check=True, capture_output=True)
        return directory / f"oats_{version}_x64-setup.exe", directory / "latest.json", directory / "ephemeral.pub", node

    def test_current_signed_app_overlay_verifies_real_signature_and_source_version(self):
        with tempfile.TemporaryDirectory() as directory:
            installer, feed, key, node = self.signed_app_fixture(Path(directory) / "current")
            result = builder.verify_app_installer(installer, feed, key, node)
            self.assertEqual(result['version'], builder.source_app_version())
            self.assertEqual(result['sha256'], builder.digest(installer))
            installer.write_bytes(installer.read_bytes()[:-1] + b'!')
            with self.assertRaisesRegex(ValueError, 'signature verification'):
                builder.verify_app_installer(installer, feed, key, node)

    def test_signed_app_overlay_rejects_wrong_key_and_signed_old_version(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            installer, feed, key, node = self.signed_app_fixture(root / "current")
            other = self.signed_app_fixture(root / "other")
            with self.assertRaisesRegex(ValueError, 'signature verification'):
                builder.verify_app_installer(installer, feed, other[2], node)
            old = self.signed_app_fixture(root / "old", '0.8.1')
            with self.assertRaisesRegex(ValueError, 'current source app version'):
                builder.verify_app_installer(*old)

    def test_overlay_compilation_refuses_missing_or_tampered_installer_before_compiler(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            with self.assertRaisesRegex(ValueError, 'requires the current signed installer'):
                builder.compile_setup({'app_version':'0.8.8'}, root)
            installer, feed, key, node = self.signed_app_fixture(root / "current")
            def tamper(source, output, size):
                output.write(b'MZ changed after verification')
            with patch.object(builder.shutil, 'copyfileobj', side_effect=tamper), self.assertRaisesRegex(ValueError, 'changed before embedding'):
                builder.compile_setup({'app_version':'0.8.8'}, root, app_installer=installer, update_feed=feed, public_key=key, node=node)

    def test_overlay_bounds_and_relabelled_feed_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            installer, feed, key, node = self.signed_app_fixture(Path(directory) / "current")
            with patch.object(builder, 'MAX_INSTALLER', installer.stat().st_size - 1), self.assertRaisesRegex(ValueError, '512 MiB'):
                builder.verify_app_installer(installer, feed, key, node)
            manifest=builder.read(feed)
            manifest['version']='0.8.99'
            feed.write_bytes(builder.encoded(manifest))
            with self.assertRaisesRegex(ValueError, 'signature verification'):
                builder.verify_app_installer(installer, feed, key, node)

    def test_overlay_embeds_verified_current_app_without_relabelling_immutable_payload(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            installer, feed, key, node = self.signed_app_fixture(root / "current")
            folder=root / 'build'; folder.mkdir()
            immutable=[{'name':'untouched.part001','sha256':'a'*64}]
            manifest={'app_version':'0.8.8','parts':immutable}
            actual_run=subprocess.run
            compiler=[]
            def commands(args, **kwargs):
                if str(args[0]).endswith('csc.exe'):
                    compiler.append(args)
                    return subprocess.CompletedProcess(args,0)
                return actual_run(args,**kwargs)
            with patch.object(builder.subprocess,'run',side_effect=commands):
                builder.compile_setup(manifest,folder,app_installer=installer,update_feed=feed,public_key=key,node=node)
            emitted=builder.read(folder / 'bundle.json')
            self.assertEqual(emitted['app_version'],builder.source_app_version())
            self.assertEqual(emitted['payload_app_version'],'0.8.8')
            self.assertEqual(emitted['parts'],immutable)
            self.assertEqual(builder.digest(folder / '.build/app-installer.exe'),emitted['app_installer_sha256'])
            self.assertTrue(any(arg.endswith(',app-installer.exe') for arg in compiler[0]))
            self.assertTrue(any(arg.endswith(',setup-worker.zip') for arg in compiler[0]))
            self.assertFalse(any(arg.endswith(',app-installer.exe') for arg in compiler[1]),'Repair remains a small folder-only utility')
            self.assertFalse(any(arg.endswith(',setup-worker.zip') for arg in compiler[1]))

    def test_setup_worker_contains_current_sources_and_is_importable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            worker = builder.embed_setup_worker(root)
            with zipfile.ZipFile(worker) as archive:
                self.assertEqual(archive.namelist(), list(builder.SETUP_WORKER_FILES))
                for name in archive.namelist():
                    self.assertEqual(archive.read(name), (builder.REPO / "stt_lab" / name).read_bytes())
            subprocess.run([sys.executable, "-I", "-B", "-c", (
                "import sys;sys.path.insert(0,sys.argv[1]);"
                "from sttbench.runtime import api;assert callable(api.transcribe);"
                "assert api.direct_openvino.__file__.startswith(sys.argv[1]);"
            ), str(worker)], cwd=root, check=True)

    def test_sherpa_payload_uses_the_shared_cpython_base(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            python = root / "Scripts/python.exe"
            python.parent.mkdir()
            python.touch()
            site = root / "Lib/site-packages"
            versions = {"sherpa-onnx": "1.13.5", "sherpa-onnx-core": "1.13.5",
                        "numpy": "2.2.6", "scipy": "1.15.3"}
            components = ["sherpa_onnx", "numpy", "numpy.libs", "scipy", "scipy.libs"]
            components += [name.replace("-", "_") + "-" + version + ".dist-info"
                           for name, version in versions.items()]
            for component in components:
                directory = site / component
                directory.mkdir(parents=True)
                (directory / "fixture").write_bytes(b"local package")
            info = {"version": [3, 12], "platform": "win32", "bits": 64,
                    "site": str(site), "packages": versions}
            sources = builder.Sources()
            with patch.object(builder.subprocess, "check_output", return_value=json.dumps(info)):
                interpreter = builder.add_sherpa_runtime(sources, python)
            self.assertEqual(interpreter, "@PACKAGE@/sherpa-venv/Scripts/python.exe")
            self.assertEqual(json.loads(sources["setup/sherpa-packages.json"].data), versions)
            self.assertEqual(set(sources) - {"setup/sherpa-packages.json"},
                             {"sherpa-venv/Lib/site-packages/" + name + "/fixture" for name in components})

    def smoke_fixture(self, bundle, device="GPU"):
        (bundle / "cache").mkdir()
        candidate = {"models": {"trelis": {"device": device, "backend": "openvino" if device == "GPU" else "transformers"}, "nemotron":{}, "indicconformer":{}}}
        (bundle / "candidate-runtime.json").write_bytes(builder.encoded(candidate))
        return candidate

    def test_gpu_smoke_checks_direct_meeting_on_generated_audio_and_preserves_stock_worker(self):
        with tempfile.TemporaryDirectory() as folder:
            bundle = Path(folder)
            candidate = self.smoke_fixture(bundle)
            worker = bundle / "worker"
            runtime = worker / "sttbench/runtime"
            runtime.mkdir(parents=True)
            registry = '{"models":[{"id":"nemotron"},{"id":"indicconformer"},{"id":"trelis"}]}'
            (worker / "models.json").write_text(registry, encoding="utf-8")
            candidate["registry_path"] = str(worker / "models.json")
            (bundle / "candidate-runtime.json").write_bytes(builder.encoded(candidate))
            stock = "def transcribe(spec, audio, options):\n    assert 'meeting_direct_openvino' not in options\n    return {'status': 'ok'}\n"
            (runtime / "api.py").write_text(stock, encoding="utf-8")
            signed_worker = bundle / "setup-worker.zip"
            direct = (
                "import wave\n"
                "def transcribe(spec, audio, options):\n"
                "    assert options['meeting_direct_openvino'] is True\n"
                "    assert spec['id'] == 'trelis' and spec['device'] == 'GPU'\n"
                "    with wave.open(str(audio), 'rb') as clip:\n"
                "        assert (clip.getnchannels(), clip.getsampwidth(), clip.getframerate()) == (1, 2, 16000)\n"
                "        assert any(clip.readframes(32000))\n"
                "    return {'status': 'ok', 'provenance': {'implementation': 'direct_openvino',\n"
                "        'execution_devices': {'encoder': ['GPU.0'], 'decoder': ['GPU.0']},\n"
                "        'openvino_disk_cache_hits': {'encoder': False, 'decoder': False}}}\n"
            )
            with zipfile.ZipFile(signed_worker, "w") as archive:
                archive.writestr("models.json", registry)
                archive.writestr("sttbench/__init__.py", "")
                archive.writestr("sttbench/runtime/__init__.py", "")
                archive.writestr("sttbench/runtime/api.py", direct)

            def run(python, args, cwd, timeout):
                self.assertEqual(timeout, 300)
                return subprocess.run([sys.executable, "-I", "-B", *args], cwd=cwd,
                                      capture_output=True, text=True, check=True, timeout=timeout).stdout

            with patch.object(configure, "isolated", side_effect=run) as runner:
                result = configure.smoke(bundle, signed_worker)
            self.assertTrue(result["passed"])
            self.assertTrue(result["direct_cache_prepared"])
            self.assertEqual(set(result["models"]), {"nemotron", "indicconformer", "trelis", "trelis_meeting"})
            self.assertEqual(result["models"]["trelis_meeting"]["openvino_disk_cache_hits"], {"encoder": False, "decoder": False})
            self.assertEqual(runner.call_count, 4)
            self.assertEqual((runtime / "api.py").read_text(encoding="utf-8"), stock)
            self.assertEqual(list((bundle / "cache").iterdir()), [])

    def test_cpu_smoke_runs_both_engines_and_removes_generated_audio(self):
        with tempfile.TemporaryDirectory() as folder:
            bundle = Path(folder)
            self.smoke_fixture(bundle, device="cpu")
            with patch.object(configure, "isolated", return_value='{"status":"ok","timing":{}}') as runner:
                result = configure.smoke(bundle)
            self.assertTrue(result["passed"])
            self.assertEqual(set(result["models"]), {"trelis", "nemotron", "indicconformer"})
            self.assertEqual(runner.call_count, 3)
            self.assertTrue(all(call.kwargs["timeout"] == 300 for call in runner.call_args_list))
            self.assertTrue(all("transcribe" in call.args[1][1] for call in runner.call_args_list))
            self.assertEqual(list((bundle / "cache").iterdir()), [])
            self.assertEqual(result["candidate_sha256"], builder.digest(bundle / "candidate-runtime.json"))

    def test_failed_smoke_never_publishes_success(self):
        with tempfile.TemporaryDirectory() as folder:
            bundle = Path(folder)
            self.smoke_fixture(bundle)
            with patch.object(configure, "isolated", return_value='{"status":"failed","error":{"code":"gpu_failed"}}'):
                with self.assertRaisesRegex(RuntimeError, "speech test failed"):
                    configure.smoke(bundle)
            self.assertFalse((bundle / "speech-check.json").exists())
            self.assertEqual(configure.read(bundle / "speech-check-failure.json")["model"], "nemotron")
            self.assertEqual(list((bundle / "cache").iterdir()), [])

    def test_failed_gpu_inference_identifies_trelis_and_invalidates_old_success(self):
        with tempfile.TemporaryDirectory() as folder:
            bundle = Path(folder)
            self.smoke_fixture(bundle)
            (bundle / "speech-check.json").write_text('{"passed":true}')
            with patch.object(configure, "isolated", side_effect=['{"status":"ok"}', '{"status":"failed","error":"GPU compile failed"}']):
                with self.assertRaisesRegex(RuntimeError, "Trelis"):
                    configure.smoke(bundle)
            self.assertFalse((bundle / "speech-check.json").exists())
            self.assertEqual(configure.read(bundle / "speech-check-failure.json")["model"], "trelis")

    def test_unverified_fallback_or_cpu_graph_cannot_pass_gpu_setup(self):
        cases = [
            {"implementation": "optimum_openvino", "direct_openvino_fallback": {"code": "load_failed"},
             "execution_devices": {"encoder": ["GPU.0"], "decoder": ["GPU.0"]}},
            {"implementation": "direct_openvino", "execution_devices": {"encoder": ["GPU.0"], "decoder": ["CPU"]}},
        ]
        for direct in cases:
            with self.subTest(direct=direct), tempfile.TemporaryDirectory() as folder:
                bundle = Path(folder)
                self.smoke_fixture(bundle)
                worker = bundle / "setup-worker.zip"
                worker.touch()
                with patch.object(configure, "isolated", side_effect=['{"status":"ok"}'] * 3 + [
                                                                        json.dumps({"status": "ok", **direct})]):
                    with self.assertRaisesRegex(RuntimeError, "Trelis"):
                        configure.smoke(bundle, worker)
                failure = configure.read(bundle / "speech-check-failure.json")
                self.assertEqual((failure["model"], failure["check"]), ("trelis", "trelis_meeting"))
                self.assertFalse((bundle / "speech-check.json").exists())
                self.assertEqual(list((bundle / "cache").iterdir()), [])

    def test_verified_stock_fallback_preserves_gpu_and_reports_unprepared_direct_cache(self):
        with tempfile.TemporaryDirectory() as folder:
            # The setup CLI resolves its root before preparing or activating
            # a package. Runner TEMP can be the short Windows alias of that path.
            root = Path(folder).resolve(strict=True)
            bundle = root / "packages" / ("e" * 20)
            bundle.mkdir(parents=True)
            candidate = self.smoke_fixture(bundle)
            for name in ("python_executable", "worker_script", "registry_path"):
                path = bundle / name
                path.touch()
                candidate[name] = str(path)
            (bundle / "candidate-runtime.json").write_bytes(builder.encoded(candidate))
            worker = bundle / "setup-worker.zip"
            worker.touch()
            fallback = {"status": "ok", "implementation": "optimum_openvino", "stock_source_and_export_verified": True,
                        "execution_devices": {"encoder": ["GPU.0"], "decoder": ["GPU.0"]},
                        "direct_openvino_fallback": {"code": "load_failed"}}
            with patch.object(configure, "isolated", side_effect=['{"status":"ok"}'] * 3 + [ json.dumps(fallback)]):
                result = configure.smoke(bundle, worker)
            self.assertTrue(result["passed"])
            self.assertFalse(result["direct_cache_prepared"])
            self.assertEqual(result["models"]["trelis_meeting"], fallback)
            self.assertEqual(configure.activate(bundle, root), {"activated": True, "device": "GPU"})
            self.assertEqual(configure.read(root / "runtime.json"), candidate)

    def test_integrity_failure_aborts_instead_of_offering_cpu_retry(self):
        with tempfile.TemporaryDirectory() as folder:
            bundle = Path(folder)
            self.smoke_fixture(bundle)
            worker = bundle / "setup-worker.zip"
            worker.touch()
            error = {"status": "unavailable", "error": {"code": "direct_assets_unverified"}}
            with patch.object(configure, "isolated", side_effect=['{"status":"ok"}', '{"status":"ok"}', json.dumps(error)]):
                with self.assertRaisesRegex(RuntimeError, "direct_assets_unverified"):
                    configure.smoke(bundle, worker)
            failure = configure.read(bundle / "speech-check-failure.json")
            self.assertFalse(failure["allow_cpu_retry"])
            self.assertFalse((bundle / "speech-check.json").exists())

    def test_smoke_receipt_cannot_activate_a_different_device_configuration(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            bundle = root / "packages" / ("e" * 20)
            bundle.mkdir(parents=True)
            self.smoke_fixture(bundle, device="cpu")
            with patch.object(configure, "isolated", return_value='{"status":"ok"}'):
                configure.smoke(bundle)
            (bundle / "candidate-runtime.json").write_bytes(builder.encoded({"models": {"trelis": {"device": "GPU", "backend": "openvino"}}}))
            with self.assertRaisesRegex(ValueError, "speech check"):
                configure.activate(bundle, root)
            self.assertFalse((root / "runtime.json").exists())

    def test_old_gpu_receipt_cannot_activate_without_direct_evidence(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            bundle = root / "packages" / ("e" * 20)
            bundle.mkdir(parents=True)
            self.smoke_fixture(bundle)
            configure.write_new(bundle / "speech-check.json", {"passed": True,
                                "candidate_sha256": builder.digest(bundle / "candidate-runtime.json")})
            with self.assertRaisesRegex(ValueError, "GPU meeting speech check"):
                configure.activate(bundle, root)
            self.assertFalse((root / "runtime.json").exists())

    def test_work_directories_preserve_existing_files_and_reject_other_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory).resolve()
            config = {"models": {"trelis": {"backend": "openvino", "cache_dir": str(bundle / "cache/openvino")}}}
            configure.ensure_working_directories(config, bundle)
            sentinel = bundle / "cache/openvino/existing-cache"
            sentinel.write_bytes(b"preserved")
            configure.ensure_working_directories(config, bundle)
            self.assertEqual(sentinel.read_bytes(), b"preserved")
            config["models"]["trelis"]["cache_dir"] = str(bundle / "recordings")
            with self.assertRaises(ValueError):
                configure.ensure_working_directories(config, bundle)
            self.assertFalse((bundle / "recordings").exists())

    def test_prepare_creates_backend_work_directories_before_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory).resolve()
            (bundle / "setup").mkdir()
            gate = bundle / "gate.onnx"
            gate.write_bytes(b"synthetic gate")
            template = {"models": {
                "trelis": {"backend": "openvino", "cache_dir": "@PACKAGE@/cache/openvino", "export_path": "@PACKAGE@/models/export"}},
                "speech_gate": {"model_path": "@PACKAGE@/gate.onnx", "model_sha256": builder.digest(gate)}}
            (bundle / "setup/runtime-template.json").write_bytes(builder.encoded(template))
            def check_before_model_validation(*args, stdin):
                self.assertIn("trelis", json.loads(stdin)["models"])
                self.assertNotIn(stdin, args[1][1])
                self.assertTrue((bundle / "cache/openvino").is_dir(), "Trelis cache missing on fresh setup")
                return "verified"
            with patch.object(configure, "isolated", side_effect=check_before_model_validation):
                configure.prepare(bundle, "GPU")
            self.assertEqual(list((bundle / "cache/openvino").iterdir()), [])

    def test_embedded_crt_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            inputs, output = root / "inputs", root / "output"
            (inputs / "msvc").mkdir(parents=True)
            output.mkdir()
            verified = {}
            for name in builder.CRT_FILES:
                data = b"MZ test fixture " + name.encode()
                (inputs / "msvc" / name).write_bytes(data)
                verified["msvc/" + name] = {"sha256": hashlib.sha256(data).hexdigest()}
            (inputs / "verified-inputs.json").write_bytes(builder.encoded({"files": verified}))
            manifest = {}
            builder.embed_msvc(manifest, output, inputs)
            with zipfile.ZipFile(output / "msvc-runtime.zip") as zipped:
                raw = zipped.read("payload-manifest.json")
                files = json.loads(raw)["files"]
                self.assertEqual({entry["path"] for entry in files}, {"python/" + name for name in builder.CRT_FILES})
                self.assertEqual(manifest["runtime_manifest_sha256"], hashlib.sha256(raw).hexdigest())
                self.assertEqual(manifest["runtime_bytes"], sum(f["size"] for f in files))
                for entry in files:
                    self.assertEqual(hashlib.sha256(zipped.read(entry["path"])).hexdigest(), entry["sha256"])
            (inputs / "msvc" / "vcruntime140_1.dll").unlink()
            with self.assertRaisesRegex(ValueError, "Complete Microsoft CRT"):
                builder.embed_msvc({}, output, inputs)

    def test_split_zip64_roundtrip(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            sources = builder.Sources()
            data = bytes(range(256)) * 31
            sources.add("models/test.bin", data=data)
            sources.add("setup/example.json", data=builder.encoded({"public": True}))
            manifest = builder.archive(sources, folder, "a" * 20, limit=1700)
            self.assertGreater(len(manifest["parts"]), 3)
            for part in manifest["parts"]:
                self.assertLessEqual(part["size"], 1700)
                self.assertEqual(builder.digest(folder / part["name"]), part["sha256"])
            joined = b"".join((folder / p["name"]).read_bytes() for p in manifest["parts"])
            with zipfile.ZipFile(io.BytesIO(joined)) as zipped:
                self.assertEqual(zipped.read("models/test.bin"), data)
                payload = zipped.read("payload-manifest.json")
                self.assertEqual(hashlib.sha256(payload).hexdigest(), manifest["payload_manifest_sha256"])

    def test_private_paths_and_names_rejected(self):
        for name in ("../x", "C:/x", "/x", "a\\b", "python/CON.txt", "python/a."):
            with self.subTest(name=name), self.assertRaises(ValueError):
                builder.safe_name(name)
        with self.assertRaises(ValueError):
            builder.scan_public_text("metadata.json", b'{"source":"C:\\\\Users\\\\74463\\\\secret"}')

    def test_inputs_are_case_insensitive_and_integrity_checked(self):
        sources = builder.Sources()
        sources.add("setup/a.txt", data=b"verified", expected="0" * 64)
        with self.assertRaises(ValueError):
            sources.add("setup/A.txt", data=b"duplicate")
        with tempfile.TemporaryDirectory() as folder, self.assertRaises(ValueError):
            builder.archive(sources, folder, "b" * 20, limit=100)

    def test_relocation_and_escape(self):
        with tempfile.TemporaryDirectory() as folder:
            bundle = Path(folder).resolve()
            self.assertEqual(configure.rebase({"path": "@PACKAGE@/worker/worker.py"}, bundle), {"path": str(bundle / "worker/worker.py")})
            with self.assertRaises(ValueError):
                configure.rebase("@PACKAGE@/../outside", bundle)

    def test_atomic_publication_preserves_existing_data(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "runtime.json"
            configure.write_new(path, {"original": True})
            before = path.read_bytes()
            with self.assertRaises(FileExistsError):
                configure.write_new(path, {"overwrite": True})
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(list(Path(folder).iterdir()), [path])
            with self.assertRaises(ValueError):
                configure.activate(Path(folder) / "packages/test", Path(folder))


if __name__ == "__main__":
    unittest.main()
