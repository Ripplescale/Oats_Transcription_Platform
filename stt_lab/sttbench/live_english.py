"""Pinned English recognizer for the isolated live-call preview.

Only preview installers stage this optional pack. It has no entry in the set
of models approved for a public release, dictation or saved-transcript jobs.
"""
from pathlib import Path
import shutil
import tempfile

from sttbench.runtime.sherpa import verify_files

NAME = "sherpa-onnx-streaming-zipformer-en-2023-06-26"
URL = "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/" + NAME + ".tar.bz2"
ARCHIVE = {"size": 310414022, "lfs": {"sha256": "639e25b578e9e997131402199419c13a941f8e4e198e2da1ce57dbf5cf401282"}}
FILES = {
    "joiner": "joiner-epoch-99-avg-1-chunk-16-left-128.int8.onnx",
    "decoder": "decoder-epoch-99-avg-1-chunk-16-left-128.int8.onnx",
    "tokens": "tokens.txt",
    "encoder": "encoder-epoch-99-avg-1-chunk-16-left-128.int8.onnx"
}
HASHES = {
    "joiner": "abd5e30f3f16fc510605c6029dba33f10e4386bd75c5bdc30cf94076864db10d",
    "decoder": "780c63ee94c7cfa314211172e5d09b406c0da2beab5c40ea2f54cc95670b76a5",
    "tokens": "49e3c2646595fd907228b3c6787069658f67b17377c60aeb8619c4551b2316fb",
    "encoder": "5022b2eca5b19d1bc104fcf33e26bc32604b7df553cd2e1f62e31dc7b05e9c87"
}
SPEC = {"id": "zipformer", "model_id": "zipformer", "language_modes": ["english"],
        "repo_id": "csukuangfj/" + NAME, "source_revision": ARCHIVE["lfs"]["sha256"],
        "decoding": {"language": "english", "task": "transcribe"}, "license": "apache-2.0",
        "language_prompts": {"english": "en"}, "status": "preview"}


def options(root):
    return {"backend": "sherpa_onnx", "artifact_path": str(root), "device": "cpu",
            "files": FILES, "sha256": HASHES, "threads": 1}


def verify(root):
    return verify_files("zipformer", options(root), tuple(FILES))


def install_if_bundled(lab: Path, data: Path, config: dict) -> None:
    """Retain verified files even when an installer or test ZIP is moved."""
    source = lab / "live-english"
    if not source.exists():
        return
    verify(source)
    parent = data / "runtime"
    parent.mkdir(parents=True, exist_ok=True)
    target = parent / NAME
    if not target.exists():
        with tempfile.TemporaryDirectory(dir=parent) as tmp:
            staging = Path(tmp) / NAME
            staging.mkdir()
            for name in (*FILES.values(), "LICENSE.txt", "NOTICE.txt"):
                shutil.copyfile(source / name, staging / name)
            verify(staging)
            staging.rename(target)
    verify(target)
    config["preview_english_path"] = str(target)
