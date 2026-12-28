"""Stage pinned local Nemotron and IndicConformer assets for the STT worker."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


INDIC_REPO = "parismitaglobalsolutions/indicconformer-sherpa-onnx"
INDIC_REVISION = "9721eb71eea141fae0982cfcdb9dd2e3d4953c4a"
INDIC_LANGUAGES = (
    "as", "bn", "brx", "doi", "gu", "kn", "ks", "kok", "mai", "ml", "mni",
    "mr", "ne", "or", "pa", "sa", "sat", "sd", "ta", "te", "ur",
)
NEMOTRON_LANGUAGES = (
    "ar", "bg", "cs", "da", "de", "es", "et", "fi", "fr", "hr", "hu", "it", "ja",
    "ko", "nb", "nl", "pl", "pt", "ro", "ru", "sk", "sv", "tr", "uk", "vi", "zh",
)
NEMOTRON_FILES = {
    "encoder": "encoder.int8.onnx",
    "decoder": "decoder.int8.onnx",
    "joiner": "joiner.int8.onnx",
    "tokens": "tokens.txt",
}
INDIC_BASE = f"https://huggingface.co/{INDIC_REPO}"


def sha256(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def curl(*args):
    return subprocess.run(
        ["curl.exe" if os.name == "nt" else "/usr/bin/curl", "--disable",
         "--proto", "=https", "--proto-redir", "=https", "--fail", "--silent", "--show-error", "--location",
         "--connect-timeout", "20", "--max-time", "900", "--retry", "2", *args],
        check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def stage_file(dst, valid, *, seed=None, url=None):
    if dst.is_file() and valid(dst):
        return sha256(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=dst.parent, prefix=f".{dst.name}.")
    os.close(fd)
    partial = Path(name)
    try:
        if seed and seed.is_file() and valid(seed):
            shutil.copyfile(seed, partial)
        elif url:
            curl("--output", str(partial), url)
        else:
            raise ValueError(f"Verified source unavailable for {dst.name}")
        if not valid(partial):
            raise ValueError(f"Checksum or size mismatch for {dst.name}")
        digest = sha256(partial)
        partial.replace(dst)
        return digest
    finally:
        partial.unlink(missing_ok=True)


def hf_file_matches(path, entry):
    if path.stat().st_size != entry["size"]:
        return False
    if entry.get("lfs"):
        return sha256(path) == entry["lfs"]["oid"]
    hasher = hashlib.sha1()
    hasher.update(f"blob {entry['size']}\0".encode("ascii"))
    hasher.update(path.read_bytes())
    return hasher.hexdigest() == entry["oid"]


def hf_tree():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "tree.json"
        curl("--output", str(path), f"https://huggingface.co/api/models/{INDIC_REPO}/tree/{INDIC_REVISION}?recursive=true")
        entries = json.loads(path.read_text(encoding="utf-8"))
    return {entry["path"]: entry for entry in entries if entry["type"] == "file"}


def write_config(path, family, languages, python):
    config = {"backend": "sherpa_onnx", "threads": 4, "languages": languages}
    if python:
        config["python_executable"] = str(python)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", delete=False, dir=path.parent, prefix=f".{family}.",
    ) as file:
        partial = Path(file.name)
        json.dump(config, file, indent=2)
        file.write("\n")
    try:
        partial.replace(path)
    finally:
        partial.unlink(missing_ok=True)


def stage_nemotron(benchmark, summary, assets):
    runs = [run for run in summary["runs"]
            if run["model"] == "nemotron" and run["status"] == "complete"]
    if {run["language"] for run in runs} != {"ja", "es"}:
        raise ValueError("The source summary must contain verified Japanese and Spanish Nemotron runs")
    hashes = runs[0]["model_sha256"]
    if any(run["model_sha256"] != hashes for run in runs):
        raise ValueError("The paired runs used different Nemotron assets")
    target = assets / "nemotron"
    source = benchmark / "assets/models/nemotron"
    for name in NEMOTRON_FILES.values():
        expected = hashes[name]
        stage_file(target / name, lambda path: sha256(path) == expected, seed=source / name)
    entry = {"artifact_path": str(target), "files": NEMOTRON_FILES,
             "sha256": {role: hashes[name] for role, name in NEMOTRON_FILES.items()},
             "source_url": runs[0]["model_source"], "source_revision": "560ms-int8-2026-06-11"}
    return {language: entry for language in NEMOTRON_LANGUAGES}


def stage_indic(benchmark, assets):
    tree = hf_tree()
    model_names = {lang: f"{lang}/model.int8.onnx" for lang in INDIC_LANGUAGES}
    needed = {"tokens.txt", *model_names.values()}
    if missing := needed.difference(tree):
        raise ValueError(f"Pinned IndicConformer export is missing {sorted(missing)}")
    target = assets / "indicconformer"
    seed = benchmark / "assets/models/indicconformer" if benchmark is not None else None
    base = f"{INDIC_BASE}/resolve/{INDIC_REVISION}"
    tokens = stage_file(target / "tokens.txt", lambda path: hf_file_matches(path, tree["tokens.txt"]),
                        seed=seed / "tokens.txt" if seed else None, url=f"{base}/tokens.txt")
    languages = {}
    for language, name in model_names.items():
        digest = stage_file(target / name, lambda path: hf_file_matches(path, tree[name]),
                            seed=seed / "model.int8.onnx" if seed and language == "ta" else None,
                            url=f"{base}/{name}")
        languages[language] = {
            "artifact_path": str(target), "files": {"model": name, "tokens": "tokens.txt"},
            "sha256": {"model": digest, "tokens": tokens}, "source_url": f"{base}/{name}",
            "source_revision": INDIC_REVISION,
        }
        print(f"IndicConformer {language} verified ({len(languages)}/{len(model_names)})", flush=True)
    return languages


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--benchmark", type=Path, required=True, help="Previous pinned-language benchmark directory")
    parser.add_argument("--summary", type=Path, required=True, help="Verified benchmark summary.json")
    parser.add_argument("--assets", type=Path, required=True, help="Local directory for verified model files")
    parser.add_argument("--study", type=Path, required=True, help="Worker install study with a configs directory")
    parser.add_argument("--python-executable", type=Path, help="Optional dedicated Python with sherpa-onnx installed")
    args = parser.parse_args()
    benchmark = args.benchmark.resolve(strict=True)
    assets = args.assets.resolve()
    study = args.study.resolve()
    python = args.python_executable.resolve(strict=True) if args.python_executable else None
    summary = json.loads(args.summary.read_text(encoding="utf-8"))
    nemotron = stage_nemotron(benchmark, summary, assets)
    write_config(study / "configs/nemotron.json", "nemotron", nemotron, python)
    print(f"Nemotron: {len(nemotron)} pinned languages ready", flush=True)
    indic = stage_indic(benchmark, assets)
    write_config(study / "configs/indicconformer.json", "indicconformer", indic, python)
    print(f"IndicConformer: {len(indic)} pinned languages ready", flush=True)


if __name__ == "__main__":
    main()
