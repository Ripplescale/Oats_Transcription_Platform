"""Prepare only the pinned Trelis source and non-private speech for disposable CI jobs."""
import csv
import io
import tarfile
import subprocess
import hashlib
import json
import os
from pathlib import Path
import runpy
import sys
import wave

HERE = Path(__file__).resolve().parent
LAB = HERE.parents[1] / "stt_lab"
sys.path.insert(0, str(LAB / "tools"))
REVISION = "eab1188fd2d0e91f2584229b32b3bfe1901c896c"
# Google FLEURS, Conneau et al. 2022, Hindi test, CC BY 4.0.
# https://huggingface.co/datasets/google/fleurs  https://creativecommons.org/licenses/by/4.0/
HINDI = [
    (1766, "10011266027513218401.wav",
     "217f3abbd8e9cd3767d6e8b87d49fbf82421fc920a103de026b4586d7e644dc5",
     "121762e001e94e3db4c53ee252f44f328ea6dffe538646b9fb225c3394187bde"),
    (1778, "10027305580492162464.wav",
     "e15385240ea707ea4edfce9db06808efc73658090d132015b8baee99514e2f30",
     "99827044a3e93a7eba797066a27ca715cb2311b6d9441e91b71879b5ab0d5241"),
]


def source(root):
    import model_assets
    spec = model_assets.load_spec("trelis")
    if (spec["repo_id"], spec["source_revision"]) != ("Trelis/whisper-hinglish-preview", REVISION):
        raise ValueError("Unexpected model")
    path = Path(model_assets.fetch("trelis", lab_root=root)["artifact_path"])
    print("Checked Trelis revision", path.name, flush=True)


def fixtures(root):
    import numpy as np
    import imageio_ffmpeg
    # Keep the original checksums, licensing, decoder and text normalization.
    public = runpy.run_path(str(HERE.parent / "qualify-live-english.py"))
    load = public["load_fixtures"]
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    en = load(ffmpeg)
    url = public["ROOT"].replace("en_us", "hi_in")
    read_url = public["read_url"]
    refs = {row[1]: row for row in csv.reader(read_url(url+"test.tsv").decode("utf-8").splitlines(),
            delimiter="\t", quoting=csv.QUOTE_NONE) if len(row) >= 4}
    prefix = read_url(url+"audio/test.tar.gz", 4_000_000, partial=True)
    needed = {entry[1]: entry for entry in HINDI}
    hi = {}
    with tarfile.open(mode="r|gz", fileobj=io.BytesIO(prefix)) as archive:
        for item in archive:
            name = Path(item.name).name
            if name not in needed or not item.isfile() or item.size > 1_000_000:
                continue
            key, _, audio_digest, ref_digest = needed.pop(name)
            data = archive.extractfile(item).read()
            text = refs[name][3]
            if (str(key) != refs[name][0] or hashlib.sha256(data).hexdigest() != audio_digest
                    or hashlib.sha256(text.encode()).hexdigest() != ref_digest):
                raise ValueError("Public Hindi reference changed")
            pcm = subprocess.run([ffmpeg, "-nostdin", "-loglevel", "error", "-protocol_whitelist",
                                  "pipe", "-i", "pipe:0", "-ar", "16000", "-ac", "1", "-f",
                                  "s16le", "pipe:1"], input=data, capture_output=True,
                                 check=True, timeout=20).stdout
            hi["hi_in/"+str(key)] = (text, np.frombuffer(pcm, dtype="<i2").astype(np.float32)/32768)
            if not needed:
                break
    if len(en) != 7 or len(hi) != 2:
        raise ValueError("Incomplete public test set")
    # The first two ten-second clips are used
    # for paired throughput, with no silence skipping or dropped words.
    clips = []
    def add(name, language, text, pcm):
        if len(pcm) > 30 * 16000:
            raise ValueError("Clip too long")
        data = np.rint(pcm * 32768).astype("<i2").tobytes()
        data = data.ljust(10 * 32000, b"\0")
        idx = len(clips)
        with wave.open(str(root / f"{idx}.wav"), "wb") as out:
            out.setparams((1, 2, 16000, 0, "NONE", ""))
            out.writeframes(data)
        clips.append(dict(name=name, language=language, seconds=len(data)/32000,
                          reference=text, pcm_sha256=hashlib.sha256(data).hexdigest()))
    for name in sorted(en):
        add(name, "english", *en[name])
    for name in sorted(hi):
        add(name, "hindi", *hi[name])
    # This checks mixed-script prompting. It is not a natural code-switched call.
    first = min(hi.values(), key=lambda pair: len(pair[1]))
    second = min(en.values(), key=lambda pair: len(pair[1]))
    add("joined/hi_en", "hinglish", first[0]+" "+second[0],
        np.concatenate([first[1], np.zeros(4000, dtype=np.float32), second[1]]))
    (root / "clips.json").write_text(json.dumps(clips), encoding="utf-8")
    print("Prepared public clips", [(c["name"], c["seconds"], c["pcm_sha256"][:12]) for c in clips])


def convert(root):
    import ctranslate2
    from transformers import AutoTokenizer
    path = root / "models" / "trelis" / REVISION
    tok = AutoTokenizer.from_pretrained(str(path), local_files_only=True, trust_remote_code=False)
    if tok.encode("<|mixedcode|>", add_special_tokens=False) != [51866]:
        raise ValueError("Custom prompt mismatch")
    conv = ctranslate2.converters.TransformersConverter(str(path), load_as_float16=True,
                                                       trust_remote_code=False)
    conv.convert(str(root / "ct2"), quantization="int8_float32")
    print("Converted the same Trelis checkpoint, no second recognizer")


if __name__ == "__main__":
    base = Path(os.environ["RUNNER_TEMP"]) / "trelis-probe"
    base.mkdir(exist_ok=True)
    {"source": source, "fixtures": fixtures, "convert": convert}[sys.argv[1]](base)
