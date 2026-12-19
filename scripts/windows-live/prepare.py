"""Build the offline English speech payload on a disposable Windows x64 runner."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from contextlib import closing

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
LAB = REPO / "stt_lab"
sys.path.insert(0, str(LAB / "tools"))
import install_local_worker as worker
from sttbench.live_english import install_if_bundled

PYTHON_URL = ("https://github.com/astral-sh/python-build-standalone/releases/download/20261215/"
              "cpython-3.12.16%2B20261215-x86_64-pc-windows-msvc-install_only.tar.gz")
PYTHON_SHA256 = "b5bd28026facbca690b9bd546d98e638a1fa9351298de0896f0d31073c4e7a81"
LOCK = HERE / "windows-py312.txt"


def sha(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def include_python(name: str) -> bool:
    """Keep the interpreter and runtime libraries, omitting tools and debug symbols."""
    path = PurePosixPath(name)
    if (path.is_absolute() or ".." in path.parts or "\\" in name or ":" in name
            or path.parts[:1] != ("python",)):
        raise ValueError("Unexpected interpreter archive member")
    # CPython ships maintenance scripts such as ctypes/macholib/fetch_macholib.bat.
    # Only runtime files belong in the preview. The final archive check still
    # rejects scripts from any other source or wheel.
    if path.suffix.lower() in {".pdb", ".pyc", ".lib", ".exp", ".bat", ".cmd", ".ps1"}:
        return False
    if "__pycache__" in path.parts:
        return False
    if len(path.parts) == 2:
        return path.name in ("python.exe", "LICENSE.txt") or path.suffix.lower() == ".dll"
    if path.parts[1] == "DLLs":
        return not path.name.lower().startswith(("_tkinter", "tcl86", "tk86"))
    return path.parts[1] == "Lib" and path.parts[2] not in {
        "site-packages", "test", "ensurepip", "venv", "idlelib", "tkinter", "turtledemo"}


def install_python(stage: Path, scratch: Path) -> None:
    source = scratch / "runtime.tar.gz"
    subprocess.run(["curl.exe", "--fail", "--location", "--retry", "3", "--proto", "=https",
                    "--silent", "--show-error", "-o", str(source), PYTHON_URL], check=True)
    if source.stat().st_size != 47_572_318 or sha(source) != PYTHON_SHA256:
        raise ValueError("Windows Python archive checksum mismatch")
    with tarfile.open(source, "r|gz") as archive:
        for item in archive:
            if item.isfile() and include_python(item.name):
                dest = stage / item.name
                dest.parent.mkdir(parents=True, exist_ok=True)
                with archive.extractfile(item) as reader, dest.open("xb") as writer:
                    shutil.copyfileobj(reader, writer)
    python = stage / "python"
    # _pth disables system and user site packages, registry search and
    # PYTHONPATH. Job-specific entry points explicitly add their own folder.
    (python / "python312._pth").write_text(".\nDLLs\nLib\nLib/site-packages\n", encoding="ascii")
    wheels = scratch / "wheels"
    subprocess.run([sys.executable, "-I", "-B", "-m", "pip", "install", "--target", str(wheels),
                    "--ignore-installed", "--no-compile", "--require-hashes", "--only-binary=:all:",
                    "--disable-pip-version-check", "-r", str(LOCK)], check=True)
    for package in wheels.iterdir():
        if package.name.lower() in {"scripts", "bin", "include", "__pycache__"}:
            continue
        dest = python / "Lib/site-packages" / package.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        if package.is_dir():
            # NumPy loads extension helpers from numpy._core.tests at
            # import time. Preserve the complete pinned package layout.
            shutil.copytree(package, dest, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        else:
            shutil.copyfile(package, dest)
    # A PC without Visual Studio may not have the Microsoft runtime on PATH.
    for dll in (REPO / "frontend/src-tauri/binaries/msvc-runtime").glob("*.dll"):
        if not (python / dll.name).exists():
            shutil.copyfile(dll, python / dll.name)
    if not (python / "msvcp140.dll").is_file() or not (python / "LICENSE.txt").is_file():
        raise ValueError("Missing runtime dependencies or license")
    probe = """import sys, pathlib, importlib.metadata
root = pathlib.Path(sys.executable).parent.resolve()
assert sys.flags.isolated and all(pathlib.Path(p).resolve().is_relative_to(root) for p in sys.path)
import numpy, scipy.signal, onnxruntime, sherpa_onnx
assert importlib.metadata.version('sherpa-onnx') == '1.13.5'
assert onnxruntime.__version__ == '1.30.0'
print("Isolated Windows speech libraries ready", sys.version.split()[0])"""
    subprocess.run([str(python / "python.exe"), "-B", "-c", probe], cwd=scratch, check=True)


def pack(stage: Path, archive: Path) -> None:
    # Use short, relative paths. Only the new app workspace receives a
    # runtime.json, with the final absolute location filled in at launch.
    config = {"version": 1, **worker.install_worker_source(stage),
              "python_executable": str(stage / "python/python.exe"),
              "models": {"nemotron": {"backend": "sherpa_onnx", "threads": 1, "languages": {}}},
              "network_inference": False, "summaries_enabled": False}
    subprocess.run([sys.executable, "-I", "-B", str(REPO / "scripts/stage-live-english.py"),
                    str(stage.parent / "live-english")], check=True)
    install_if_bundled(stage.parent, stage, config)
    config["speech_gate"] = worker.install_speech_gate(stage, download=True)
    for node, names in ((config, ("worker_script", "registry_path", "python_executable", "preview_english_path")),
                        (config["speech_gate"], ("model_path",))):
        for key in names:
            node[key] = Path(node[key]).resolve(strict=True).relative_to(stage).as_posix()
    template = json.dumps(config, ensure_ascii=True, indent=2)
    if str(stage.drive).lower() in template.lower():
        raise ValueError("The English template still contains a build path")
    (stage / "english-template.json").write_text(template, encoding="utf-8")
    with closing(sqlite3.connect(stage / "meeting_minutes.sqlite")) as db:
        db.execute("VACUUM")
    total = 0
    with zipfile.ZipFile(archive, "x", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for p in sorted(stage.rglob("*")):
            if p.is_symlink() or p.is_junction():
                raise ValueError("Linked package entry")
            if not p.is_file():
                continue
            rel = p.relative_to(stage).as_posix()
            if p.suffix.lower() in {".pdb", ".pyc", ".ps1", ".cmd", ".bat", ".pfx", ".key"}:
                raise ValueError("Unexpected package entry " + rel)
            if len(rel) > 165:
                raise ValueError("Long package path " + rel)
            total += p.stat().st_size
            z.write(p, rel)
        if not 0 < total < 1024**3:
            raise ValueError("Unexpected unpacked size")
        print("English package", len(z.filelist), "files,", round(total / 2**20, 1), "MiB unpacked")
    digest = sha(archive)
    with Path(os.environ["GITHUB_ENV"]).open("a", encoding="utf-8") as env:
        print("OATS_PORTABLE_DIGEST=" + digest, file=env)
    print("English runtime ZIP", digest, round(archive.stat().st_size / 2**20, 1), "MiB")


def main() -> None:
    if (sys.platform != "win32" or sys.version_info[:2] != (3, 12)
            or os.environ.get("GITHUB_ACTIONS") != "true"):
        raise SystemExit("Use a Windows x64 test runner with Python 3.12")
    with tempfile.TemporaryDirectory(prefix="oats-eng-") as directory:
        scratch = Path(directory).resolve()
        stage = scratch / "data"
        stage.mkdir()
        install_python(stage, scratch)
        pack(stage, Path(os.environ["RUNNER_TEMP"]) / "english-runtime.zip")


if __name__ == "__main__":
    main()
