"""Install the isolated Apple silicon Trelis preview from the Oats app bundle."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import venv
import wave

HERE = Path(__file__).resolve().parent
LOCK = HERE / "macos-py312.lock.txt"
# The build places this script next to the worker installer in stt_lab/tools.
TOOLS = HERE if (HERE / "install_local_worker.py").is_file() else HERE.parents[1] / "stt_lab" / "tools"
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(TOOLS.parent))
import install_local_worker as worker
import model_assets
from sttbench.local_worker import disable_network, job_model
from sttbench.manifest import digest, file_digest, read_json
from sttbench.runtime.api import transcribe, warmup


def prepare_python(root: Path) -> Path:
    key = digest([str(Path(sys.executable).resolve()), sys.version, platform.machine(), file_digest(LOCK)])[:20]
    target = root / "runtime" / f"trelis-mlx-{key}"
    python = target / "bin" / "python"
    marker = target / ".installed"
    if not marker.is_file():
        print("Installing verified Apple silicon speech libraries", flush=True)
        venv.EnvBuilder(with_pip=True, symlinks=True).create(target)
        subprocess.run([python, "-I", "-B", "-m", "pip", "--isolated", "--disable-pip-version-check",
                        "install", "--only-binary=:all:", "--no-deps", "--require-hashes", "--no-cache-dir",
                        "--index-url", "https://pypi.org/simple", "-r", LOCK], check=True)
        subprocess.run([python, "-I", "-B", "-m", "pip", "--isolated", "check"], check=True)
        marker.touch()
    # Preserve the path into this venv, even when bin/python is a symlink.
    return python


def check_dependencies() -> None:
    import certifi
    import mlx.core as mx
    import mlx.nn
    import numpy
    import onnxruntime
    import scipy.signal
    import tokenizers

    if not mx.metal.is_available():
        raise RuntimeError("The Trelis MLX preview needs Apple Metal.")
    os.environ.setdefault("SSL_CERT_FILE", certifi.where())
    print("Trelis speech libraries ready for Apple Metal", flush=True)


def trelis_config(artifact: str) -> dict:
    return {"backend": "mlx", "device": "gpu", "mlx_schedule": "pipeline",
            "mlx_pair": True, "artifact_path": artifact, "num_beams": 1,
            "meeting_direct_openvino": False}


def smoke_test(config: dict, root: Path) -> None:
    """Check the selected GPU, source hashes and offline decode before activation."""
    spec, runtime = job_model(config, {"profile": "trelis-20", "language_mode": "hinglish"})
    if spec["id"] != "trelis" or runtime["backend"] != "mlx":
        raise RuntimeError("The preview must use the local Trelis MLX worker.")
    print("Loading the verified Trelis model offline", flush=True)
    loaded = warmup(spec, runtime)
    if loaded["status"] != "ok":
        raise RuntimeError(f"Trelis MLX warmup failed: {loaded.get('error')}")
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        wav = Path(tmp) / "test.wav"
        with wave.open(str(wav), "wb") as clip:
            clip.setparams((1, 2, 16000, 0, "NONE", ""))
            clip.writeframes(bytes(32000))
        result = transcribe(spec, wav, {**runtime, "max_new_tokens": 2})
    if result["status"] != "ok":
        raise RuntimeError(f"Trelis MLX decode failed: {result.get('error')}")
    proof = result["provenance"]
    if proof.get("implementation") != "trelis_mlx" or proof.get("device") != "gpu":
        raise RuntimeError("The local speech check did not run on the Trelis MLX backend.")


def existing_runtime(active: Path) -> dict:
    if not active.exists():
        return {}
    previous = read_json(active)
    models = previous.get("models", {})
    if (set(models) != {"trelis"} or models["trelis"].get("backend") != "mlx"
            or previous.get("preview_english_path")):
        raise RuntimeError("Use a separate Oats MLX preview data folder. Your existing setup was preserved.")
    return previous


def provision(root: Path) -> None:
    active = root / "runtime.json"
    previous = existing_runtime(active)
    print("Preparing Trelis for English, Hindi and Hinglish", flush=True)
    source = model_assets.fetch("trelis", lab_root=root / "lab")
    config = {**previous, "version": 1, **worker.install_worker_source(root),
              "python_executable": sys.executable,
              "models": {"trelis": trelis_config(str(source["artifact_path"]))},
              "speech_gate": worker.install_speech_gate(root, download=True),
              "summaries_enabled": False, "network_inference": False}
    disable_network()
    smoke_test(config, root)
    config["models"]["trelis"]["mac_live_ready"] = True
    candidate = root / "runtime" / f"candidate-{digest(config)[:16]}.json"
    if not candidate.exists():
        worker._write_new_json(candidate, config)
    elif read_json(candidate) != config:
        raise ValueError("The staged setup has changed. Your existing setup was preserved.")
    if existing_runtime(active) != previous:
        raise RuntimeError("Your speech setup changed while installing. Please retry.")
    worker.activate_runtime(root, candidate)
    print("Oats speech setup complete", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, default=Path.home() / "Library/Application Support/Oats MLX Preview")
    parser.add_argument("--check-dependencies", action="store_true")
    parser.add_argument("--in-venv", action="store_true", help=argparse.SUPPRESS)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--english-only", action="store_true", help="Use Trelis for English calls.")
    selection.add_argument("--multilingual", action="store_true", help="Use Trelis for English, Hindi and Hinglish.")
    args = parser.parse_args()
    if sys.platform != "darwin" or platform.machine() != "arm64" or sys.version_info[:2] != (3, 12):
        parser.error("Use the native Apple silicon preview with the bundled Python 3.12.")
    import fcntl

    root = args.data_root.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    if not args.check_dependencies:
        existing_runtime(root / "runtime.json")
    if args.in_venv:
        if sys.prefix == sys.base_prefix or Path(sys.prefix).parent != root / "runtime":
            parser.error("Run speech setup in the Oats MLX preview's private environment.")
        check_dependencies()
        if not args.check_dependencies:
            provision(root)
        return
    with (root / "macos-setup.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        python = prepare_python(root)
        result = subprocess.run([python, "-I", "-B", __file__, "--in-venv", *sys.argv[1:]])
        raise SystemExit(result.returncode)


if __name__ == "__main__":
    main()
