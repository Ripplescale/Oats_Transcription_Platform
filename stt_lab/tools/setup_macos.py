"""Install the Oats speech worker on macOS from the app's private Python 3.12."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import venv
import wave

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))
import install_local_worker as worker
import model_assets
import provision_local_asr as multilingual
from sttbench.local_worker import disable_network, job_model
from sttbench.manifest import digest, file_digest, read_json
from sttbench.runtime import transcribe
from sttbench.runtime.sherpa import verify_assets

LOCK = TOOLS / "macos-py312.lock.txt"
NEMOTRON = "sherpa-onnx-nemotron-3.5-asr-streaming-0.6b-560ms-int8-2026-06-11"
NEMOTRON_URL = f"https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/{NEMOTRON}.tar.bz2"
NEMOTRON_ARCHIVE = {"size": 475271763, "lfs": {
    "sha256": "c6bf5e0df765f9d5b43bc9e0536d4b4b3e7d40bdf5ecf13e45f134c51c05ae3a"}}
NEMOTRON_SHA256 = {
    "encoder": "012e9321373af99021415e0b0eb3ec827b4be3153be6f30d9b448fe65e896e68",
    "decoder": "19f9c98fc6d0a2c33a65a43b36fdb2e914c26c0aa9764be3aebc502a1e982fb0",
    "joiner": "4101c7c679a0bc30483794b27a059e34e79232aa2068d78d51231a22c8b0d7ce",
    "tokens": "729cc103155bafa785f9cd45746cd41cabe97eab7182fc04d594129587958f8a",
}


def prepare_python(root: Path) -> Path:
    # Existing jobs keep their exact interpreter even after a dependency upgrade.
    key = digest([str(Path(sys.executable).resolve()), sys.version, platform.machine(),
                  file_digest(LOCK)])[:20]
    location = root / "runtime" / f"macos-{key}"
    python = location / "bin" / "python"
    ready = location / ".installed"
    if not ready.is_file():
        print("Installing verified local speech libraries", flush=True)
        venv.EnvBuilder(with_pip=True, symlinks=True).create(location)
        subprocess.run([python, "-I", "-m", "pip", "--isolated", "--disable-pip-version-check",
                        "install", "--only-binary=:all:", "--require-hashes", "--no-cache-dir",
                        "--index-url", "https://pypi.org/simple", "-r", LOCK], check=True)
        subprocess.run([python, "-I", "-m", "pip", "check"], check=True)
        ready.touch()
    # Do not resolve this symlink. The path into the venv selects its packages.
    return python


def install_nemotron(assets: Path) -> dict:
    target = assets / NEMOTRON
    entry = {"artifact_path": str(target), "files": multilingual.NEMOTRON_FILES,
             "sha256": NEMOTRON_SHA256, "source_url": NEMOTRON_URL,
             "source_revision": "560ms-int8-2026-06-11"}
    if not target.exists():
        assets.mkdir(parents=True, exist_ok=True)
        archive = assets / f"{NEMOTRON}.tar.bz2.part"
        model_assets.download_file(urllib.request.build_opener(), NEMOTRON_URL, archive, NEMOTRON_ARCHIVE)
        with tempfile.TemporaryDirectory(dir=assets) as temporary:
            staging = Path(temporary) / NEMOTRON
            staging.mkdir()
            # Copy only the four expected regular files, without interpreting archive paths.
            names = {f"{NEMOTRON}/{name}": name for name in entry["files"].values()}
            with tarfile.open(archive, "r|bz2") as tar:
                for member in tar:
                    name = names.get(member.name.removeprefix("./"))
                    if name and member.isfile():
                        with tar.extractfile(member) as source, (staging / name).open("xb") as dest:
                            shutil.copyfileobj(source, dest)
            verify_assets("nemotron", {**entry, "artifact_path": str(staging)})
            staging.rename(target)
        archive.unlink()
    verify_assets("nemotron", entry)
    return {lang: entry for lang in multilingual.NEMOTRON_LANGUAGES}


def trelis_config(artifact: str, mps: bool) -> dict:
    # The float16 Metal decoder produced repeated punctuation on spoken audio.
    # Bfloat16 keeps the same weight size and the wider float32 exponent range.
    return {"backend": "transformers", "device": "mps" if mps else "cpu",
            "dtype": "bfloat16" if mps else "float32", "artifact_path": artifact,
            "threads": min(4, os.cpu_count() or 1), "num_beams": 1,
            "meeting_direct_openvino": False}


def smoke_test(config: dict, directory: Path) -> None:
    """Exercise local decoding with generated PCM before replacing runtime.json."""
    with tempfile.TemporaryDirectory(dir=directory) as work:
        wav = Path(work) / "test.wav"
        with wave.open(str(wav), "wb") as audio:
            audio.setparams((1, 2, 16000, 0, "NONE", ""))
            audio.writeframes(bytes(32000))
        for name, language in (("trelis", "hinglish"), ("nemotron", "ja"), ("indicconformer", "ta")):
            if name not in config["models"]:
                continue
            print(f"Testing {name} offline", flush=True)
            spec, runtime = job_model(config, {"profile": f"{name}-20", "language_mode": language})
            # Load one model at a time, and stop after two tokens on the synthetic clip.
            result = transcribe(spec, wav, {**runtime, "reuse_model": False, "max_new_tokens": 2})
            if result["status"] != "ok":
                raise RuntimeError(f"{name} setup check failed: {result.get('error')}")


def check_dependencies() -> bool:
    import certifi
    import onnxruntime
    import scipy.signal
    import sherpa_onnx
    import torch
    from transformers import WhisperForConditionalGeneration, WhisperProcessor

    os.environ.setdefault("SSL_CERT_FILE", certifi.where())
    return platform.machine() == "arm64" and torch.backends.mps.is_available()


def provision(root: Path, include_languages: bool, mps: bool) -> None:
    active = root / "runtime.json"
    previous = read_json(active) if active.exists() else {}
    models = dict(previous.get("models", {}))
    print("Preparing English, Hindi and Hinglish", flush=True)
    trelis = model_assets.fetch("trelis", lab_root=root / "lab")
    models["trelis"] = trelis_config(trelis["artifact_path"], mps)
    if include_languages:
        print("Preparing Nemotron and IndicConformer", flush=True)
        assets = root / "lab" / "models"
        nemotron = install_nemotron(assets)
        indic = multilingual.stage_indic(None, assets / multilingual.INDIC_REVISION)
        for name, languages in (("nemotron", nemotron), ("indicconformer", indic)):
            models[name] = {"backend": "sherpa_onnx", "threads": 4, "languages": languages}
    config = {**previous, "version": 1, **worker.install_worker_source(root),
              "python_executable": sys.executable, "models": models,
              "speech_gate": worker.install_speech_gate(root, download=True),
              "summaries_enabled": False, "network_inference": False}
    disable_network()
    smoke_test(config, root)
    # Only opt in after the installed model completed real Metal inference.
    # The continuous worker already consumes committed windows on both tracks.
    config["models"]["trelis"]["mac_live_ready"] = mps
    candidate = root / "runtime" / f"candidate-{digest(config)[:16]}.json"
    if not candidate.exists():
        worker._write_new_json(candidate, config)
    elif read_json(candidate) != config:
        raise ValueError("The existing staged runtime differs from the verified configuration.")
    worker.activate_runtime(root, candidate)
    print("Oats speech setup complete", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, default=Path.home() / "Library/Application Support/STTApp")
    parser.add_argument("--multilingual", action="store_true", help="Also install Nemotron and IndicConformer.")
    parser.add_argument("--cpu", action="store_true", help="Explicitly select CPU, including on Apple Silicon.")
    parser.add_argument("--check-dependencies", action="store_true", help="Check the runtime without downloading models.")
    parser.add_argument("--in-venv", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if sys.platform != "darwin" or sys.version_info[:2] != (3, 12) or platform.machine() not in ("arm64", "x86_64"):
        parser.error("Expected native Python 3.12 on an Apple Silicon or Intel Mac.")
    import fcntl
    root = args.data_root.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    if args.in_venv:
        if sys.prefix == sys.base_prefix or Path(sys.prefix).parent != root / "runtime":
            parser.error("Speech setup requires its private Python environment.")
        mps = check_dependencies() and not args.cpu
        print(f"Speech libraries ready for {'Apple Metal' if mps else 'CPU'}", flush=True)
        if not args.check_dependencies:
            provision(root, args.multilingual, mps)
        return
    with (root / "macos-setup.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        python = prepare_python(root)
        # Keep the installer lock in this parent while the private worker imports its libraries.
        result = subprocess.run([python, "-I", "-B", __file__, "--in-venv", *sys.argv[1:]])
        raise SystemExit(result.returncode)


if __name__ == "__main__":
    main()
