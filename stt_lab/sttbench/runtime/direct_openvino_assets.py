"""Asset pins for the Trelis OpenVINO export distributed by signed Windows Setup."""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

from .assets import local_path


TRELIS_IDENTITY = (
    "trelis", "Trelis/whisper-hinglish-preview", "eab1188fd2d0e91f2584229b32b3bfe1901c896c",
)

# Exact entries from the authenticated payload manifest of Setup 78df6e4376ea5af87bd6.
# Installation directories and later Setup wrappers may change. These bytes may not.
PAYLOAD_MANIFEST_SHA256 = "c893cc98c24f7ee9723e06d9f780c7502b20be10ab1564bb3906bc8680f318e0"
SETUP_IDS = {"78df6e4376ea5af87bd6", "d1acc751d82e46e9b8e0"}
SOURCE_FILES = {
    "artifact-manifest.json": (2345, "d1733e47d8fc860591afbe04bc917683a98520b3358594c44abb0fb97ec36a85"),
    "preprocessor_config.json": (357, "654cf18d3e163b948ceaf9766da56ce0b52de265d58673cf61c9376f126bd499"),
}
EXPORT_FILES = {
    "conversion-provenance.json": (843, "2f9b94f2f1db3fc34ed6174337397d47827b813957eb1bde18a022162b5f4d93"),
    "export-complete.json": (2175, "ffb1eebda58aa36ea4a5082e29aefefeda94382dcbeaa8870eb82e7a1f77a51d"),
    "config.json": (1273, "167c63bdbf1bb8a320f9689e4adb8f2e11c9cbc7f0c103be9de548b17fd64a88"),
    "generation_config.json": (4056, "588b5a3ae797ed3b1f109091a69af4057a54807f90452ef98011579b334df86b"),
    "tokenizer.json": (3930834, "a7f550dd078671273f0bebe8bdc9b3e57467792d6f721a78a8bc7fe7c4cf12c3"),
    "openvino_encoder_model.xml": (1289930, "e6fc4e404ac7c4ed7dfcfd099ff5222ffaf3fc8befcf39a6fffbb43fea9f8e78"),
    "openvino_encoder_model.bin": (1273938026, "68c03c95b870810e53085ccf745369f7e6ea6be1ef92ffb5c51411b4793fb994"),
    "openvino_decoder_model.xml": (2631509, "a0c49f5fbf675369a0355b5af4a604371bfa41a2e73752df771ec9e737ec1884"),
    "openvino_decoder_model.bin": (1813045916, "f69ccc5997aa9fafa7ef8c012189c10d2e3a81d32bcc69098b701384c3ff5508"),
}

_VERIFIED_FILES = {}


class DirectAssetError(ValueError):
    """A required model asset failed authentication."""


def reset_cache():
    _VERIFIED_FILES.clear()


def supports_model(spec):
    return tuple(spec.get(key) for key in ("model_id", "repo_id", "source_revision")) == TRELIS_IDENTITY


def recognizes_export(spec, config):
    """Recognize an official install layout or the exact receipt in a local rewrap."""
    try:
        source = local_path(spec.get("artifact_path"))
        export = local_path(config.get("export_path"))
    except (OSError, ValueError):
        return False
    trelis = source.parent
    setup = trelis.parent.parent
    standard_layout = (source == trelis / "source" and export == trelis / "openvino"
                       and trelis.name.lower() == "trelis" and trelis.parent.name.lower() == "models")
    if standard_layout and setup.name.lower() in SETUP_IDS and setup.parent.name.lower() == "packages":
        # A damaged official install must reach the signed asset checks.
        return True
    name = "conversion-provenance.json"
    size, expected = EXPORT_FILES[name]
    path = export / name
    try:
        if path.resolve(strict=True) != path:
            return False
        with path.open("rb") as stream:
            content = stream.read(size + 1)
        return len(content) == size and hashlib.sha256(content).hexdigest() == expected
    except OSError:
        return False


def _fingerprint(metadata):
    return (metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns, metadata.st_ctime_ns)


def _verify_files(root, pins, checkpoint):
    verified = {}
    for name, (size, expected) in pins.items():
        checkpoint()
        path = root / name
        if path.resolve(strict=True) != path:
            raise DirectAssetError(f"A linked file cannot be used for direct OpenVINO: {name}")
        with path.open("rb") as stream:
            before = os.fstat(stream.fileno())
            identity = (_fingerprint(before), expected)
            if before.st_size != size:
                raise DirectAssetError(f"Signed model size mismatch: {name}")
            # A fresh worker hashes every consumed file. Reuse a digest only
            # while the same local file retains its metadata in this process.
            if _VERIFIED_FILES.get(path) != identity:
                digest = hashlib.sha256()
                while block := stream.read(1024 * 1024):
                    checkpoint()
                    digest.update(block)
                if digest.hexdigest() != expected or _fingerprint(os.fstat(stream.fileno())) != identity[0]:
                    raise DirectAssetError(f"Signed model SHA-256 mismatch: {name}")
                _VERIFIED_FILES[path] = identity
        verified[name] = expected
    return verified


def verify(spec, config, checkpoint):
    """Authenticate all files consumed by direct inference and their provenance."""
    source = local_path(spec.get("artifact_path"))
    export = local_path(config.get("export_path"))
    if source == export:
        raise DirectAssetError("OpenVINO source and export must be separate directories.")
    started = time.perf_counter()
    source_hashes = _verify_files(source, SOURCE_FILES, checkpoint)
    source_seconds = time.perf_counter() - started
    started = time.perf_counter()
    export_hashes = _verify_files(export, EXPORT_FILES, checkpoint)
    sidecar = export / "conversion-provenance.json"
    receipt = json.loads(sidecar.read_bytes())
    if (receipt["model_id"], receipt["source_repo_id"], receipt["source_revision"]) != TRELIS_IDENTITY or (
        receipt["source_manifest_sha256"] != source_hashes["artifact-manifest.json"]
        or receipt["export_manifest_sha256"] != export_hashes["export-complete.json"]
    ):
        raise DirectAssetError("Signed conversion receipt does not bind the Trelis source and export manifests.")
    checkpoint()
    source_verification = {
        "artifact_path": str(source), "ok": True, "verified_hashes": source_hashes,
        "source_revision": TRELIS_IDENTITY[2], "manifest_sha256": source_hashes["artifact-manifest.json"],
        "integrity": "signed_source_processor_verified", "issues": [],
    }
    conversion = {
        "export_path": str(export), "ok": True, "verified_hashes": export_hashes,
        "integrity": "signed_consumed_assets_verified", "metadata": receipt,
        "sidecar_path": str(sidecar), "sidecar_sha256": export_hashes["conversion-provenance.json"],
        "export_manifest_sha256": export_hashes["export-complete.json"],
        "payload_manifest_sha256": PAYLOAD_MANIFEST_SHA256,
        "source_hashes_independently_verified": False, "issues": [],
    }
    return source_verification, conversion, source_seconds, time.perf_counter() - started


def verify_stock_provenance(source, conversion):
    """A technical fallback still uses the authenticated source and IR manifests."""
    if (source.get("manifest_sha256") != SOURCE_FILES["artifact-manifest.json"][1]
            or conversion.get("sidecar_sha256") != EXPORT_FILES["conversion-provenance.json"][1]
            or conversion.get("export_manifest_sha256") != EXPORT_FILES["export-complete.json"][1]):
        raise DirectAssetError("The stock fallback no longer matches the signed Trelis package.")
