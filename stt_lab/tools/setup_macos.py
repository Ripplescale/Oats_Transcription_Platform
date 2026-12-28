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


# Use the same pinned hashes for the smaller environment. The optional
# speaker estimator needs ONNX Runtime, and non-48 kHz inputs need SciPy.
CALL_LIBRARIES = {
    "certifi", "coloredlogs", "flatbuffers", "humanfriendly", "mpmath", "numpy",
    "onnxruntime", "packaging", "protobuf", "scipy", "sherpa-onnx", "sherpa-onnx-core",
    "sympy", "typing-extensions",
}


def call_requirements() -> str:
    pins = [line for line in LOCK.read_text(encoding="utf-8").splitlines()
            if line.partition("==")[0] in CALL_LIBRARIES]
    if {line.partition("==")[0] for line in pins} != CALL_LIBRARIES or len(pins) != len(CALL_LIBRARIES):
        raise ValueError("The Mac call requirements are incomplete")
    return "\n".join(pins) + "\n"


def prepare_python(root: Path, english_only: bool = False) -> Path:
    # Existing jobs keep their exact interpreter even after a dependency upgrade.
    key = digest([str(Path(sys.executable).resolve()), sys.version, platform.machine(),
                  digest(call_requirements()) if english_only else file_digest(LOCK)])[:20]
    location = root / "runtime" / f"macos-{key}"
    python = location / "bin" / "python"
    ready = location / ".installed"
    if not ready.is_file():
        print("Installing verified local speech libraries", flush=True)
        venv.EnvBuilder(with_pip=True, symlinks=True).create(location)
        lock = LOCK
        if english_only:
            lock = location / "english-requirements.txt"
            lock.write_text(call_requirements(), encoding="utf-8")
        subprocess.run([python, "-I", "-m", "pip", "--isolated", "--disable-pip-version-check",
                        "install", "--only-binary=:all:", "--require-hashes", "--no-cache-dir",
                        "--index-url", "https://pypi.org/simple", "-r", lock], check=True)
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


def trelis_config(artifact: str, apple_silicon: bool = False) -> dict:
    if apple_silicon:
        return {"backend": "mlx", "device": "gpu", "mlx_schedule": "pipeline",
                "mlx_pair": True, "artifact_path": artifact, "num_beams": 1,
                "meeting_direct_openvino": False}
    # Intel Macs use the native CPU implementation for saved recordings.
    return {"backend": "transformers", "device": "cpu", "dtype": "float32",
            "artifact_path": artifact, "threads": min(4, os.cpu_count() or 1),
            "num_beams": 1, "meeting_direct_openvino": False}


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


def check_dependencies(english_only: bool = False) -> None:
    import certifi
    import onnxruntime
    import scipy.signal
    import sherpa_onnx
    if not english_only and platform.machine() == "arm64":
        import mlx.core as mx
        import mlx.nn
        import tokenizers
        if not mx.metal.is_available():
            raise RuntimeError("Apple silicon speech setup requires Metal.")
    elif not english_only:
        import torch
        from transformers import WhisperForConditionalGeneration, WhisperProcessor

    os.environ.setdefault("SSL_CERT_FILE", certifi.where())


def verify_english(config: dict) -> None:
    """Load the same streaming decoder used by the first English recording."""
    from sttbench.live_stream import Decoder, Track, RATE
    import numpy as np
    spec, runtime = job_model(config, {"profile": "nemotron-20", "language_mode": "english",
                                       "workflow_role": "live-final"})
    if spec["id"] != "zipformer":
        raise ValueError("The English call model is missing from this Mac preview")
    decoder = Decoder(spec, {**runtime, "speech_gate": config.get("speech_gate")})
    # A short tone checks the decoder path without a microphone.
    tone = (.02 * np.sin(2 * np.pi * 220 * np.arange(RATE) / RATE)).astype(np.float32)
    tracks = [Track(name, 0.) for name in ("system", "microphone")]
    for track in tracks:
        track.feed(decoder, 1., (tone, np.ones(RATE, dtype=bool), [], 0))
        track.close()
    if not decoder.decode(tracks, lambda: True):
        raise RuntimeError("English decoder did not finish the two-track setup test")


def provision_english(root: Path) -> None:
    """First-time call setup. Existing workspaces can upgrade using full setup."""
    if (root / "runtime.json").exists():
        raise ValueError("Use full setup to update an existing speech installation")
    from sttbench.live_english import install_if_bundled
    print("Preparing English calls", flush=True)
    config = {"version": 1, **worker.install_worker_source(root), "python_executable": sys.executable,
              "models": {"nemotron": {"backend": "sherpa_onnx", "threads": 1, "languages": {}}},
              "summaries_enabled": False, "network_inference": False}
    install_if_bundled(TOOLS.parent, root, config)
    if not config.get("preview_english_path"):
        raise ValueError("This preview needs the bundled English call model")
    config["speech_gate"] = worker.install_speech_gate(root, download=True)
    disable_network()
    verify_english(config)
    if (root / "runtime.json").exists():
        raise ValueError("Speech configuration changed during setup")
    activate(root, config)


def provision(root: Path, include_languages: bool, apple_silicon: bool) -> None:
    active = root / "runtime.json"
    previous = read_json(active) if active.exists() else {}
    models = dict(previous.get("models", {}))
    print("Preparing English, Hindi and Hinglish", flush=True)
    trelis = model_assets.fetch("trelis", lab_root=root / "lab")
    models["trelis"] = trelis_config(trelis["artifact_path"], apple_silicon)
    print("Preparing live speech recognition", flush=True)
    assets = root / "lab" / "models"
    models["nemotron"] = {"backend": "sherpa_onnx", "threads": 2,
                          "languages": install_nemotron(assets)}
    if include_languages:
        print("Preparing IndicConformer", flush=True)
        indic = multilingual.stage_indic(None, assets / multilingual.INDIC_REVISION)
        models["indicconformer"] = {"backend": "sherpa_onnx", "threads": 4, "languages": indic}
    config = {**previous, "version": 1, **worker.install_worker_source(root),
              "python_executable": sys.executable, "models": models,
              "speech_gate": worker.install_speech_gate(root, download=True),
              "summaries_enabled": False, "network_inference": False}
    from sttbench.live_english import install_if_bundled
    install_if_bundled(TOOLS.parent, root, config)
    disable_network()
    smoke_test(config, root)
    # Preserve compatibility for saved Trelis jobs.
    config["models"]["trelis"]["mac_live_ready"] = apple_silicon
    activate(root, config)


def activate(root: Path, config: dict) -> None:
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
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--multilingual", action="store_true", help="Also install IndicConformer.")
    selection.add_argument("--english-only", action="store_true", help="First-time setup for English calls.")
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
        check_dependencies(args.english_only)
        print("Native speech libraries ready", flush=True)
        if not args.check_dependencies:
            if args.english_only:
                provision_english(root)
            else:
                provision(root, args.multilingual, platform.machine() == "arm64")
        return
    with (root / "macos-setup.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        python = prepare_python(root, args.english_only)
        # Keep the installer lock in this parent while the private worker imports its libraries.
        result = subprocess.run([python, "-I", "-B", __file__, "--in-venv", *sys.argv[1:]])
        raise SystemExit(result.returncode)


if __name__ == "__main__":
    main()
