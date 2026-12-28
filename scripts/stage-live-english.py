"""Materialize the optional Apache-licensed English pack for preview builds only."""
from __future__ import annotations

import argparse
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "stt_lab"))
from sttbench import live_english as pack
from sttbench.manifest import file_digest


def download(url: str, target: Path, sha: str) -> None:
    subprocess.run(["curl.exe" if sys.platform == "win32" else "curl",
                    "--fail", "--silent", "--show-error", "--location", "--proto", "=https",
                    "--retry", "3", "--output", str(target), url], check=True)
    if file_digest(target) != sha:
        raise ValueError(f"Upstream checksum changed for {target.name}")


def stage(target: Path):
    if target.exists():
        pack.verify(target)
        if not all((target / name).is_file() for name in ("LICENSE.txt", "NOTICE.txt")):
            raise ValueError("The preview pack needs its notices")
        return
    target.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as work:
        scratch = Path(work)
        source = scratch / "english.tar.bz2"
        download(pack.URL, source, pack.ARCHIVE["lfs"]["sha256"])
        if source.stat().st_size != pack.ARCHIVE["size"]:
            raise ValueError("Unexpected English model archive size")
        folder = scratch / "verified"
        folder.mkdir()
        files = {f"{pack.NAME}/{name}": name for name in pack.FILES.values()}
        with tarfile.open(source, "r|bz2") as archive:
            for member in archive:
                name = files.get(member.name.removeprefix("./"))
                if not name or not member.isfile():
                    continue
                with archive.extractfile(member) as src, (folder / name).open("xb") as dest:
                    shutil.copyfileobj(src, dest)
        pack.verify(folder)
        download("https://www.apache.org/licenses/LICENSE-2.0.txt", folder / "LICENSE.txt",
                 "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30")
        (folder / "NOTICE.txt").write_text(
            "English streaming Zipformer model. Apache License 2.0.\n"
            "Int8 ONNX weights and tokens from the k2-fsa sherpa-onnx release, unchanged.\n"
            "https://huggingface.co/csukuangfj/" + pack.NAME + "\n"
            "https://huggingface.co/marcoyang/icefall-libri-giga-pruned-transducer-stateless7-streaming-2023-04-04\n"
            "https://github.com/k2-fsa/icefall/pull/984\n" + pack.URL + "\n", encoding="utf-8")
        folder.rename(target)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", type=Path)
    stage(parser.parse_args().target.resolve())
