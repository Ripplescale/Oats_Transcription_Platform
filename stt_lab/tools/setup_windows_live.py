"""Create a separate, offline Windows data directory for a live-preview build.

Use a locally built preview with its own Tauri identifier. Run with Python 3.12
and point --installed-runtime at the verified complete setup's runtime.json.
Choose a NEW --preview-root outside the installed data directory and OneDrive.
Start the preview via Start-xx.ps1 -DataRoot <preview-root> -AppPath <preview-exe>
so the user's saved data-location.json cannot select the production workspace.

The verified Nemotron pack and its interpreter are shared, read-only. This
does not install an app, launch an executable, download assets or migrate jobs.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3
import sys
import tempfile
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import install_local_worker as worker
from provision_local_asr import NEMOTRON_FILES, NEMOTRON_LANGUAGES
from setup_macos import NEMOTRON_SHA256  # Same pinned archive on both platforms.
from sttbench.manifest import read_json
from sttbench.runtime.sherpa import verify_assets


# CPython 3.12 Windows x64. The lightweight Sherpa environment has NumPy
# and SciPy but does not expose the ONNX Runtime Python interface. Bundle
# only the CPU runtime and its version helper. No installer runs on the PC.
SPEAKER_WHEELS = {
    "onnxruntime-1.30.0-cp312-cp312-win_amd64.whl": "f3501472571f1b1eee50e017851e7929f5ea37312d2d8c2494a19e8fc58b4a38",
    "packaging-26.3-py3-none-any.whl": "d7193f7c8e4e93f444fde0262bf90af30e16fa0ad0ad44cb553c87339b23cd1c",
}


def _speaker_modules(lab: Path, root: Path) -> None:
    """Extract the pinned packages into the private preview, never into either installed venv."""
    target = root / "runtime" / "windows-speakers"
    with tempfile.TemporaryDirectory(dir=target.parent) as temp:
        stage = Path(temp) / target.name
        for name, expected in SPEAKER_WHEELS.items():
            with (lab / "speaker-wheels" / name).open("rb") as file:
                if hashlib.file_digest(file, "sha256").hexdigest() != expected:
                    raise ValueError("Speaker package checksum mismatch")
                file.seek(0)
                package = name.split("-", 1)[0]
                with zipfile.ZipFile(file) as wheel:
                    for member in wheel.namelist():
                        if member.startswith((package + "/", package + "-")):
                            wheel.extract(member, stage)
                if not (stage / package / "__init__.py").is_file():
                    raise ValueError("Missing speaker package")
        # Only these two verified wheel payloads can populate the new directory.
        stage.rename(target)


def _local(path: Path) -> Path:
    if (not path.is_absolute() or path.drive.startswith("\\\\") or ".." in path.parts
            or any(part.lower().startswith("onedrive") for part in path.parts)):
        raise ValueError("Choose an absolute local path outside OneDrive")
    for part in (path, *path.parents):
        if part.is_symlink() or (part.exists() and getattr(part.lstat(), "st_file_attributes", 0) & 0x400):
            raise ValueError("Preview paths cannot contain a link or junction")
    return path.resolve()


def _verified_model(runtime: Path) -> dict:
    family = read_json(runtime)["models"]["nemotron"]
    if family.get("backend") != "sherpa_onnx":
        raise ValueError("Install the shared Nemotron speech pack first")
    python = _local(Path(family["python_executable"]))
    package = python.parent.parent.parent
    if (not python.is_file() or package.parent != runtime.parent / "packages"
            or python != package / "sherpa-venv/Scripts/python.exe"):
        raise ValueError("Use the complete setup's packaged Sherpa interpreter")
    languages = family["languages"]
    code = next((c for c in ("ja", "es") if c in languages), None)
    if not code:
        raise ValueError("Missing the shared Nemotron language receipt")
    pack = languages[code]
    assets = _local(Path(pack["artifact_path"]))
    if (assets != package / "models/nemotron" or pack["files"] != NEMOTRON_FILES
            or pack["sha256"] != NEMOTRON_SHA256
            or pack.get("source_revision") != "560ms-int8-2026-06-11"):
        raise ValueError("The installed Nemotron receipt differs from the supported release")
    verify_assets("nemotron", pack)
    # Discard private settings, developer paths and any unrelated worker options.
    receipt = {"artifact_path": str(assets), "files": NEMOTRON_FILES, "sha256": NEMOTRON_SHA256,
               "source_revision": pack["source_revision"]}
    return {"backend": "sherpa_onnx", "python_executable": str(python), "threads": 2,
            "languages": {key: receipt for key in NEMOTRON_LANGUAGES if key in languages}}


def prepare(installed_runtime: Path, preview_root: Path) -> Path:
    runtime = _local(installed_runtime)
    root = _local(preview_root)
    if runtime.name != "runtime.json" or not runtime.is_file():
        raise ValueError("Pass the existing complete setup's runtime.json")
    if root.is_relative_to(runtime.parent) or root.exists():
        raise ValueError("Choose a new preview directory outside the installed data root")
    model = _verified_model(runtime)
    root.mkdir(parents=True)
    config = {"version": 1, "python_executable": model["python_executable"],
              "models": {"nemotron": model}, "network_inference": False,
              "summaries_enabled": False, **worker.install_worker_source(root)}
    # Reuse only the pinned detector. A missing detector leaves audio at its
    # recorded level and never blocks the call.
    detector = read_json(runtime).get("speech_gate") or {}
    if detector.get("model_path") and detector.get("model_sha256") == worker.SILERO_SHA256:
        try:
            source = _local(Path(detector["model_path"]))
            if source.is_relative_to(runtime.parent) and source.is_file():
                config["speech_gate"] = worker.install_speech_gate(root, source)
        except (OSError, ValueError):
            pass
    from sttbench.live_english import install_if_bundled
    lab = Path(__file__).resolve().parents[1]
    install_if_bundled(lab, root, config)
    if config.get("preview_english_path"):
        _speaker_modules(lab, root)
        config["preview_windows_speakers"] = True
    worker.job_model(config, {"profile": "nemotron-live", "language_mode": "english"})
    # DatabaseManager automatically imports a legacy database if the destination
    # is absent. An empty SQLite file keeps even the first launch isolated.
    with closing(sqlite3.connect(root / "meeting_minutes.sqlite")) as database:
        database.execute("VACUUM")
    candidate = root / "runtime.json"
    worker._write_new_json(candidate, config)
    return candidate


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--installed-runtime", type=Path, required=True)
    parser.add_argument("--preview-root", type=Path, required=True)
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("This preview requires the Windows x64 complete setup.")
    print(prepare(args.installed_runtime, args.preview_root))
