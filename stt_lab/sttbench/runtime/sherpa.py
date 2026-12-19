"""Verified local CPU assets and decoding for language-pinned Sherpa recognizers."""
from __future__ import annotations

import importlib.metadata
from pathlib import Path
import re
import time

from .assets import _asset_hash, local_path


VERSION = "1.13.5"
ROLES = {"nemotron": ("encoder", "decoder", "joiner", "tokens"),
         "indicconformer": ("model", "tokens")}


def verify_assets(model: str, config: dict) -> dict:
    return verify_files(model, config, ROLES[model])


def verify_files(model: str, config: dict, roles: tuple[str, ...]) -> dict:
    root = local_path(config["artifact_path"]).resolve(strict=True)
    if not root.is_dir() or set(config["files"]) != set(roles) or set(config["sha256"]) != set(roles):
        raise ValueError(f"Incomplete {model} model files or checksums")
    files = {}
    for role in roles:
        path = (root / config["files"][role]).resolve(strict=True)
        sha = config["sha256"][role]
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError(f"The {model} {role} file is outside its model directory or missing")
        if not re.fullmatch(r"[0-9a-f]{64}", sha) or _asset_hash(path) != sha:
            raise ValueError(f"The {model} {role} checksum differs from its installation receipt")
        files[role] = str(path)
    return {"ok": True, "artifact_path": str(root), "files": files, "sha256": dict(config["sha256"])}


def recognize(spec, raw, config, result, cache, load_dependency):
    import numpy as np

    model = spec["id"]
    language = spec["decoding"]["language"]
    if language not in spec["language_modes"]:
        raise ValueError(f"{model} does not support requested language {language}")
    if config.get("device", "cpu") != "cpu" or config.get("timestamps"):
        raise ValueError("These Sherpa recognizers return text using the CPU")
    version = importlib.metadata.version("sherpa-onnx")
    if version != VERSION:
        raise ValueError(f"Install sherpa-onnx=={VERSION} in the speech worker environment")
    sherpa = load_dependency("sherpa_onnx")
    verified = result["provenance"]["asset_verification"]
    threads = config.get("threads", 4)
    if type(threads) is not int or threads < 1:
        raise ValueError("Sherpa thread count must be a positive integer")
    paths = verified["files"]
    key = ("sherpa_onnx", model, tuple(sorted(paths.items())), tuple(sorted(verified["sha256"].items())), threads)
    start = time.perf_counter()
    recognizer = cache.get(key) if config.get("reuse_model", True) else None
    reused = recognizer is not None
    if not reused:
        common = {"num_threads": threads, "provider": "cpu"}
        if model == "nemotron":
            recognizer = sherpa.OnlineRecognizer.from_transducer(**paths, enable_endpoint_detection=False, **common)
        else:
            recognizer = sherpa.OfflineRecognizer.from_nemo_ctc(**paths, **common)
        if config.get("reuse_model", True):
            cache[key] = recognizer
    result["timing"]["load_seconds"] = time.perf_counter() - start
    result["provenance"].update(device="cpu", language=language, sherpa_onnx_version=version,
                                model_reused=reused, source_url=config.get("source_url"),
                                export_revision=config.get("source_revision"))
    if model == "nemotron":
        prompt = spec["language_prompts"][language]
        result["provenance"]["language_prompt"] = prompt
    if raw is None:
        return
    start = time.perf_counter()
    samples = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768
    stream = recognizer.create_stream()
    if model == "nemotron":
        stream.set_option("language", prompt)
        stream.accept_waveform(16000, samples)
        stream.accept_waveform(16000, np.zeros(8000, dtype=np.float32))
        stream.input_finished()
        while recognizer.is_ready(stream):
            recognizer.decode_stream(stream)
        text = recognizer.get_result(stream)
    else:
        stream.accept_waveform(16000, samples)
        recognizer.decode_stream(stream)
        text = stream.result.text
    result["text"] = text.strip()
    result["timing"]["inference_seconds"] = time.perf_counter() - start
