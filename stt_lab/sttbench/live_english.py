"""Pinned English recognizer for the isolated live-call preview.

Only preview installers stage this optional pack. It has no entry in the set
of models approved for a public release or saved-transcript jobs. In the Mac
preview, the separate English dictation action can also use these weights.
"""
from pathlib import Path
import shutil
import tempfile

from sttbench.runtime.sherpa import verify_files

NAME = "sherpa-onnx-streaming-zipformer-en-2023-06-21"
URL = "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/" + NAME + ".tar.bz2"
ARCHIVE = {"size": 506956414, "lfs": {"sha256": "455f40e556aa2b20ac9d3bffd603b58002075c1193b4070938540c11efe0a4da"}}
FILES = {
    "tokens": "tokens.txt",
    "encoder": "encoder-epoch-99-avg-1.int8.onnx",
    "joiner": "joiner-epoch-99-avg-1.int8.onnx",
    "decoder": "decoder-epoch-99-avg-1.int8.onnx"
}
HASHES = {
    "tokens": "49e3c2646595fd907228b3c6787069658f67b17377c60aeb8619c4551b2316fb",
    "encoder": "32c98281c7bd8b63e3e142d007251b37f120572e8fdea9a4f5a79ce22b10ec4f",
    "joiner": "831477d390e59a61f1b6a6f763b9903e6c6366ff6034f1ddba613be82637122f",
    "decoder": "093e23c90869898f761f60aa3363f96d43b9c6e5c06a57860c3a5b3407ab8320"
}
SPEC = {"id": "zipformer", "model_id": "zipformer", "language_modes": ["english"],
        "repo_id": "csukuangfj/" + NAME, "source_revision": ARCHIVE["lfs"]["sha256"],
        "decoding": {"language": "english", "task": "transcribe", "method": "modified_beam_search",
                     "max_active_paths": 4}, "license": "apache-2.0",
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
